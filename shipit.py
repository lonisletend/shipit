#!/usr/bin/env python3
"""shipit: deploy frontend bundles and backend artifacts from GitHub release assets."""

import argparse
import codecs
import configparser
import fcntl
import hashlib
import io
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

if sys.version_info < (3, 6):
    sys.exit("shipit 需要 Python 3.6+")

# Python 3.6 under cron's C locale uses ASCII for stdio, which breaks on non-ASCII log output.
for _name in ("stdout", "stderr"):
    _stream = getattr(sys, _name)
    if codecs.lookup(_stream.encoding or "ascii").name == "ascii":
        setattr(sys, _name, io.TextIOWrapper(_stream.buffer, encoding="utf-8", line_buffering=True))

DEFAULTS = {
    "type": "dir",
    "cron": "*/10 * * * *",
    "manifest": "latest.json",
    "tag": "app-v{version}",
    "asset": "dist-v{version}.tar.gz",
    "keep": 5,
    "service": "",
    "post_deploy": "",
    "health_url": "",
    "health_timeout": 60,
    "file_mode": "0644",
}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
SERVICE_RE = re.compile(r"^[A-Za-z0-9@._:-]+$")
CRON_BEGIN = "# >>> shipit >>>"
CRON_END = "# <<< shipit <<<"
PRESERVED_PREFIX = "pre-shipit-"
CONFIG_SECTION = "project"
HTTP_TIMEOUT = 60
CHUNK_SIZE = 65536


def log(msg, name=None):
    prefix = time.strftime("%Y-%m-%d %H:%M:%S")
    if name:
        prefix += f" [{name}]"
    print(f"{prefix} {msg}", flush=True)


def default_home():
    env = os.environ.get("SHIPIT_HOME")
    if env:
        return Path(env)
    if os.geteuid() == 0:
        return Path("/etc/shipit")
    return Path.home() / ".config" / "shipit"


class Home:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.projects = self.root / "projects"
        self.state = self.root / "state"
        self.logs = self.root / "logs"
        self.locks = self.root / "locks"

    def ensure(self):
        for d in (self.projects, self.state, self.logs, self.locks):
            d.mkdir(parents=True, exist_ok=True)

    def project_names(self):
        if not self.projects.is_dir():
            return []
        return sorted(p.stem for p in self.projects.glob("*.ini"))

    def load_project(self, name):
        path = self.projects / f"{name}.ini"
        if not path.is_file():
            raise SystemExit(f"项目不存在: {name}（{path}）")
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(str(path), encoding="utf-8")
        except configparser.Error as e:
            raise SystemExit(f"{path}: 配置格式错误: {e}")
        if not parser.has_section(CONFIG_SECTION):
            raise SystemExit(f"{path}: 缺少 [{CONFIG_SECTION}] 段")
        cfg = dict(DEFAULTS)
        cfg.update(parser[CONFIG_SECTION])
        for key in ("owner", "repo", "deploy_path"):
            if not cfg.get(key):
                raise SystemExit(f"{path}: 缺少必填项 {key}")

        deploy_type = str(cfg.get("type", "dir")).strip().lower()
        if deploy_type not in ("dir", "file"):
            raise SystemExit(f"{path}: type 必须是 dir 或 file，当前为 {cfg.get('type')}")
        cfg["type"] = deploy_type

        try:
            cfg["keep"] = int(cfg["keep"])
        except ValueError:
            raise SystemExit(f"{path}: keep 必须是整数")
        if cfg["keep"] < 1:
            raise SystemExit(f"{path}: keep 必须 >= 1")

        try:
            cfg["health_timeout"] = int(cfg["health_timeout"])
        except ValueError:
            raise SystemExit(f"{path}: health_timeout 必须是整数")
        if cfg["health_timeout"] < 1:
            raise SystemExit(f"{path}: health_timeout 必须 >= 1")

        file_mode_str = str(cfg.get("file_mode", "0644")).strip() or "0644"
        try:
            file_mode_int = int(file_mode_str, 8)
        except ValueError:
            raise SystemExit(f"{path}: file_mode 必须是八进制权限（如 0644 或 0755）")
        if file_mode_int < 0 or file_mode_int > 0o777:
            raise SystemExit(f"{path}: file_mode 超出有效范围 (0000-0777)")
        cfg["file_mode"] = format(file_mode_int, "04o")
        cfg["file_mode_int"] = file_mode_int

        cfg["service"] = str(cfg.get("service", "")).strip()
        if cfg["service"] and not SERVICE_RE.match(cfg["service"]):
            raise SystemExit(f"{path}: service 包含非法字符: {cfg['service']}")
        cfg["post_deploy"] = str(cfg.get("post_deploy", "")).strip()
        cfg["health_url"] = str(cfg.get("health_url", "")).strip()
        cfg["name"] = name
        cfg["deploy_path"] = Path(cfg["deploy_path"]).expanduser()
        return cfg

    def load_state(self, name):
        path = self.state / f"{name}.json"
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        return {}

    def save_state(self, name, state):
        path = self.state / f"{name}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)


def write_config(path, data):
    parser = configparser.ConfigParser(interpolation=None)
    parser[CONFIG_SECTION] = {k: str(v) for k, v in data.items()}
    with open(str(path), "w", encoding="utf-8") as f:
        parser.write(f)


def version_key(v):
    core = v.lstrip("vV").split("-", 1)[0].split("+", 1)[0]
    return tuple(int(x) for x in re.findall(r"\d+", core))


def http_open(url, timeout=HTTP_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": "shipit"})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_latest_manifest(cfg):
    url = f"https://github.com/{cfg['owner']}/{cfg['repo']}/releases/latest/download/{cfg['manifest']}"
    with http_open(url) as resp:
        data = json.load(resp)
    version = str(data.get("version", "")).strip().lstrip("vV")
    if not version:
        raise RuntimeError(f"{url} 中没有 version 字段")
    return {
        "version": version,
        "sha256": str(data.get("sha256", "")).strip().lower(),
    }


def fetch_latest_version(cfg):
    return fetch_latest_manifest(cfg)["version"]


def asset_url(cfg, version):
    tag = cfg["tag"].format(version=version)
    asset = cfg["asset"].format(version=version)
    return f"https://github.com/{cfg['owner']}/{cfg['repo']}/releases/download/{tag}/{asset}"


def download_file(url, dest_path, expected_sha256=""):
    hasher = hashlib.sha256()
    total = 0
    with http_open(url) as resp, open(str(dest_path), "wb") as f:
        while True:
            chunk = resp.read(CHUNK_SIZE)
            if not chunk:
                break
            f.write(chunk)
            hasher.update(chunk)
            total += len(chunk)
    if total == 0:
        raise RuntimeError(f"下载产物为空: {url}")
    if expected_sha256:
        digest = hasher.hexdigest().lower()
        expected = expected_sha256.strip().lower()
        if digest != expected:
            raise RuntimeError(f"SHA-256 校验失败: 期望 {expected}，实际 {digest}")


def releases_dir(deploy_path):
    return deploy_path.parent / f".{deploy_path.name}.releases"


def release_target(cfg, version_dir):
    if cfg["type"] == "file":
        return version_dir / cfg["deploy_path"].name
    return version_dir


def release_dir_of(cfg, target):
    if target is None:
        return None
    if cfg["type"] == "file":
        return target.parent
    return target


def safe_extract(archive, dest):
    with tarfile.open(archive, "r:gz") as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
            return
        dest_real = os.path.realpath(dest)
        for m in tar.getmembers():
            target = os.path.realpath(os.path.join(dest, m.name))
            if not (m.isfile() or m.isdir()):
                raise RuntimeError(f"压缩包包含不允许的条目类型: {m.name}")
            if os.path.commonpath([dest_real, target]) != dest_real:
                raise RuntimeError(f"压缩包包含越界路径: {m.name}")
            m.mode = 0o755 if m.isdir() or m.mode & 0o100 else 0o644
            m.uid, m.gid, m.uname, m.gname = os.getuid(), os.getgid(), "", ""
        tar.extractall(dest)


def content_root(extracted):
    entries = [p for p in extracted.iterdir() if p.name not in (".DS_Store", "__MACOSX")]
    if len(entries) == 1 and entries[0].is_dir() and not (extracted / "index.html").exists():
        return entries[0]
    return extracted


def switch_symlink(deploy_path, target, deploy_type="dir"):
    rel = os.path.relpath(target, deploy_path.parent)
    preserved_target = None
    if deploy_path.exists() and not deploy_path.is_symlink():
        rdir = releases_dir(deploy_path)
        rdir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d%H%M%S")
        if deploy_type == "file":
            if not deploy_path.is_file():
                raise RuntimeError(f"{deploy_path} 已存在且不是文件或软链")
            preserved_dir = rdir / f"{PRESERVED_PREFIX}{stamp}"
            preserved_dir.mkdir(parents=True, exist_ok=True)
            preserved_target = preserved_dir / deploy_path.name
            os.rename(deploy_path, preserved_target)
            log(f"已将原有文件移至 {preserved_target}")
        else:
            if not deploy_path.is_dir():
                raise RuntimeError(f"{deploy_path} 已存在且不是目录或软链")
            preserved_target = rdir / f"{PRESERVED_PREFIX}{stamp}"
            os.rename(deploy_path, preserved_target)
            log(f"已将原有目录移至 {preserved_target}")
    tmp_link = deploy_path.with_name(f".{deploy_path.name}.shipit-tmp")
    if tmp_link.is_symlink() or tmp_link.exists():
        tmp_link.unlink()
    os.symlink(rel, tmp_link)
    os.replace(tmp_link, deploy_path)
    return preserved_target


def current_target(deploy_path):
    if deploy_path.is_symlink():
        return (deploy_path.parent / os.readlink(deploy_path)).resolve()
    return None


def list_releases(deploy_path):
    rdir = releases_dir(deploy_path)
    if not rdir.is_dir():
        return []
    return sorted(
        (p for p in rdir.iterdir() if p.is_dir() and not p.name.startswith((".", PRESERVED_PREFIX))),
        key=lambda p: version_key(p.name),
    )


def prune(cfg):
    keep = max(int(cfg["keep"]), 1)
    active_dir = release_dir_of(cfg, current_target(cfg["deploy_path"]))
    active_resolved = active_dir.resolve() if active_dir is not None else None
    releases = [p for p in list_releases(cfg["deploy_path"]) if p.resolve() != active_resolved]
    for old in releases[: max(len(releases) - (keep - 1), 0)]:
        shutil.rmtree(old)
        log(f"已清理旧版本 {old.name}", cfg["name"])


def prepare_release(cfg, version, expected_sha256=""):
    name = cfg["name"]
    deploy_path = cfg["deploy_path"]
    rdir = releases_dir(deploy_path)
    rdir.mkdir(parents=True, exist_ok=True)
    url = asset_url(cfg, version)
    with tempfile.TemporaryDirectory(prefix=".tmp-", dir=rdir) as tmp:
        tmp = Path(tmp)
        downloaded = tmp / "artifact"
        log(f"下载 {url}", name)
        download_file(url, downloaded, expected_sha256)
        if expected_sha256:
            log("SHA-256 校验通过", name)

        if cfg["type"] == "file":
            staged_dir = tmp / "release"
            staged_dir.mkdir()
            artifact_path = staged_dir / deploy_path.name
            os.rename(downloaded, artifact_path)
            artifact_path.chmod(cfg["file_mode_int"])
            staged_dir.chmod(0o755)
        else:
            extracted = tmp / "extract"
            extracted.mkdir()
            safe_extract(downloaded, extracted)
            staged_dir = content_root(extracted)
            if not any(staged_dir.iterdir()):
                raise RuntimeError("压缩包内容为空")
            staged_dir.chmod(0o755)

        final = rdir / version
        active_dir = release_dir_of(cfg, current_target(deploy_path))
        if final.exists():
            if active_dir is not None and active_dir.resolve() == final.resolve():
                staging = rdir / f".{version}.new"
                if staging.exists():
                    shutil.rmtree(staging)
                os.rename(staged_dir, staging)
                switch_symlink(deploy_path, release_target(cfg, staging), cfg["type"])
                shutil.rmtree(final)
                os.rename(staging, final)
            else:
                shutil.rmtree(final)
                os.rename(staged_dir, final)
        else:
            os.rename(staged_dir, final)
    return release_target(cfg, final)


def deploy(cfg, version, expected_sha256=""):
    target = prepare_release(cfg, version, expected_sha256)
    switch_symlink(cfg["deploy_path"], target, cfg["type"])
    return target


def systemctl_cmd(action, service):
    systemctl = shutil.which("systemctl") or "/usr/bin/systemctl"
    if os.geteuid() == 0:
        return [systemctl, action, service]
    return ["sudo", "-n", systemctl, action, service]


def is_service_active(service):
    res = subprocess.run(
        systemctl_cmd("is-active", service),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=15,
    )
    return res.returncode == 0 and res.stdout.strip() == "active"


def restart_service(cfg):
    res = subprocess.run(
        systemctl_cmd("restart", cfg["service"]),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=120,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"systemctl restart {cfg['service']} 失败（exit {res.returncode}）: {detail}")


def run_post_deploy(cfg, version, target):
    cmd = cfg["post_deploy"].format(
        version=shlex.quote(version),
        deploy_path=shlex.quote(str(cfg["deploy_path"])),
        target=shlex.quote(str(target)),
    )
    res = subprocess.run(
        cmd,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=120,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"post_deploy 命令失败（exit {res.returncode}）: {detail}")


def wait_for_health(cfg):
    url = cfg["health_url"]
    if url:
        timeout = int(cfg["health_timeout"])
        deadline = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < deadline:
            try:
                with http_open(url, timeout=5) as resp:
                    status = getattr(resp, "status", resp.getcode())
                    if 200 <= status < 400:
                        return
                    last_err = f"HTTP {status}"
            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}"
            except (urllib.error.URLError, OSError) as e:
                last_err = str(e)
            if time.monotonic() < deadline:
                time.sleep(min(2.0, max(0.05, deadline - time.monotonic())))
        raise RuntimeError(f"健康检查超时（{timeout}s）: {url} ({last_err})")
    if cfg["service"]:
        time.sleep(2)
        if not is_service_active(cfg["service"]):
            raise RuntimeError(f"服务 {cfg['service']} 重启后未处于 active 状态")


def run_post_actions(cfg, version, target, check_health=True):
    name = cfg["name"]
    if cfg["service"]:
        log(f"重启服务 {cfg['service']}", name)
        restart_service(cfg)
    if cfg["post_deploy"]:
        log("执行 post_deploy 命令", name)
        run_post_deploy(cfg, version, target)
    if check_health and (cfg["health_url"] or cfg["service"]):
        wait_for_health(cfg)
        if cfg["health_url"]:
            log(f"健康检查通过: {cfg['health_url']}", name)


def activate_with_rollback(cfg, version, target, prev_target):
    name = cfg["name"]
    preserved = switch_symlink(cfg["deploy_path"], target, cfg["type"])
    rollback_target = prev_target if prev_target is not None else preserved
    try:
        run_post_actions(cfg, version, target, check_health=True)
    except Exception as e:
        if rollback_target is not None and rollback_target.exists():
            log(f"部署 {version} 激活失败: {e}，自动回滚至 {rollback_target}", name)
            switch_symlink(cfg["deploy_path"], rollback_target, cfg["type"])
            try:
                run_post_actions(cfg, "rollback", rollback_target, check_health=False)
            except Exception as recover_err:
                log(f"警告：自动回滚后恢复动作失败: {recover_err}", name)
        raise


class ProjectLock:
    def __init__(self, home, name):
        self.path = home.locks / f"{name}.lock"
        self.fd = None

    def __enter__(self):
        self.fd = open(self.path, "w")
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.fd.close()
            return False
        return True

    def __exit__(self, *exc):
        if self.fd and not self.fd.closed:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            self.fd.close()


def check_service_permission(service):
    """Return (errors, warnings) for restarting service via systemctl."""
    errors, warnings = [], []
    if not service:
        return errors, warnings
    user = pwd.getpwuid(os.geteuid()).pw_name
    systemctl = shutil.which("systemctl") or "/usr/bin/systemctl"
    if not os.path.exists(systemctl):
        errors.append(f"未找到 systemctl（{systemctl}），无法重启服务 {service}")
    elif os.geteuid() != 0:
        try:
            res = subprocess.run(
                ["sudo", "-n", "-l", systemctl, "restart", service],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                timeout=10,
            )
            if res.returncode != 0:
                sudoers = f"/etc/sudoers.d/shipit-{service}"
                rule = f"{user} ALL=(root) NOPASSWD: {systemctl} restart {service}, {systemctl} is-active {service}"
                warnings.append(
                    f"当前用户 {user} 可能缺少免密重启服务 {service} 的权限。\n"
                    f"  一次性授权：echo {shlex.quote(rule)} | sudo tee {shlex.quote(sudoers)} && sudo chmod 440 {shlex.quote(sudoers)}"
                )
        except (OSError, subprocess.SubprocessError):
            pass
    return errors, warnings


def check_deploy_path(deploy_path, deploy_type="dir", service=""):
    """Return (errors, warnings) for deploying into deploy_path as the current user."""
    deploy_path = Path(deploy_path)
    parent = deploy_path.parent
    user = pwd.getpwuid(os.geteuid()).pw_name
    errors, warnings = [], []

    if deploy_path.exists() and not deploy_path.is_symlink():
        if deploy_type == "file" and not deploy_path.is_file():
            errors.append(f"{deploy_path} 已存在且不是文件或软链")
        elif deploy_type != "file" and not deploy_path.is_dir():
            errors.append(f"{deploy_path} 已存在且不是目录或软链")

    existing = parent
    while not existing.exists():
        existing = existing.parent
    if not os.access(existing, os.W_OK | os.X_OK):
        target = "目录" if existing == parent else "上级目录"
        msg = f"当前用户 {user} 对{target} {existing} 没有写权限（shipit 需要在 {parent} 下创建版本目录和软链）。\n"
        if any(d in (parent, *parent.parents) for d in (Path("/usr"), Path("/etc"))):
            msg += f"  {parent} 是系统目录，不建议 chown，请改用专属目录，例如 /srv/www/<项目>/html，并修改 nginx root"
        else:
            q = shlex.quote(str(parent))
            msg += f"  一次性授权：sudo mkdir -p {q} && sudo chown {user}: {q}"
        errors.append(msg)

    if deploy_type == "dir":
        blocked = [d for d in (existing, *existing.parents) if not os.stat(d).st_mode & 0o001]
        if blocked:
            warnings.append(
                "以下目录对其他用户没有 x 权限，nginx 可能无法访问（403）：" + ", ".join(map(str, blocked))
                + f"\n  修复：sudo chmod o+x {' '.join(shlex.quote(str(d)) for d in blocked)}"
            )

        if selinux_enforcing():
            label = selinux_label(existing)
            label_type = label.split(":")[2] if label and label.count(":") >= 2 else None
            if label_type and not label_type.startswith(("httpd_", "public_content")):
                warnings.append(
                    f"SELinux 处于 enforcing，{existing} 的类型为 {label_type}，nginx 可能无法读取。\n"
                    f"  修复（目录创建后执行）：sudo semanage fcontext -a -t httpd_sys_content_t {shlex.quote(str(parent) + '(/.*)?')}"
                    f" && sudo restorecon -R {shlex.quote(str(parent))}"
                )

    if service:
        svc_errors, svc_warnings = check_service_permission(service)
        errors.extend(svc_errors)
        warnings.extend(svc_warnings)
    return errors, warnings


def selinux_enforcing():
    try:
        return Path("/sys/fs/selinux/enforce").read_text().strip() == "1"
    except OSError:
        return False


def selinux_label(path):
    try:
        return os.getxattr(path, "security.selinux").decode().rstrip("\x00")
    except (AttributeError, OSError):
        return None


def run_project(home, name, force=False, dry_run=False):
    cfg = home.load_project(name)
    with ProjectLock(home, name) as acquired:
        if not acquired:
            log("已有任务在运行，跳过", name)
            return True
        state = home.load_state(name)
        current = state.get("version")
        try:
            manifest = fetch_latest_manifest(cfg)
            latest = manifest["version"]
            expected_sha256 = manifest.get("sha256", "")
        except Exception as e:
            log(f"获取最新版本失败: {e}", name)
            return False
        log(f"当前版本 {current or '无'}，最新版本 {latest}", name)
        if not force and current and version_key(latest) <= version_key(current):
            log("已是最新，无需部署", name)
            return True
        if not force and state.get("failed_version") == latest:
            log(f"版本 {latest} 上次部署失败，跳过（修复后用 --force 重试或发布更高版本）", name)
            return True
        errors, _ = check_deploy_path(cfg["deploy_path"], cfg["type"], cfg["service"])
        if errors:
            for e in errors:
                log(f"部署检查失败: {e}", name)
            return False
        if dry_run:
            extras = [f"type={cfg['type']}"]
            if cfg["service"]:
                extras.append(f"service={cfg['service']}")
            if cfg["post_deploy"]:
                extras.append("post_deploy=已配置")
            if cfg["health_url"]:
                extras.append(f"health_url={cfg['health_url']}")
            log(f"[dry-run] 将部署 {asset_url(cfg, latest)} -> {cfg['deploy_path']} ({', '.join(extras)})", name)
            return True

        prev_target = current_target(cfg["deploy_path"])
        try:
            target = prepare_release(cfg, latest, expected_sha256)
        except Exception as e:
            log(f"准备版本失败: {e}", name)
            return False

        try:
            activate_with_rollback(cfg, latest, target, prev_target)
        except Exception as e:
            log(f"部署失败: {e}", name)
            failed_state = dict(state)
            failed_state["failed_version"] = latest
            failed_state["failed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            failed_state["failed_reason"] = str(e)
            home.save_state(name, failed_state)
            return False

        home.save_state(name, {
            "version": latest,
            "previous": current if current != latest else state.get("previous"),
            "deployed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        })
        log(f"已部署 {latest} -> {cfg['deploy_path']}", name)
        try:
            prune(cfg)
        except Exception as e:
            log(f"清理旧版本失败: {e}", name)
        return True


def ask(prompt, default=None, validate=None):
    suffix = f" [{default}]" if default not in (None, "") else ""
    while True:
        value = input(f"{prompt}{suffix}: ").strip()
        if not value and default is not None:
            value = str(default)
        if not value:
            print("  不能为空")
            continue
        if validate:
            err = validate(value)
            if err:
                print(f"  {err}")
                continue
        return value


def ask_optional(prompt, default="", validate=None):
    suffix = f" [{default}]" if default not in (None, "") else ""
    while True:
        value = input(f"{prompt}{suffix}: ").strip()
        if not value:
            return default
        if validate:
            err = validate(value)
            if err:
                print(f"  {err}")
                continue
        return value


def validate_cron(expr):
    if expr.startswith("@"):
        ok = expr in ("@hourly", "@daily", "@weekly", "@monthly", "@yearly", "@annually", "@midnight", "@reboot")
        return None if ok else "不支持的 @ 表达式"
    if len(expr.split()) != 5:
        return "cron 表达式需要 5 个字段，例如 */10 * * * *"
    if not re.fullmatch(r"[\d*/,\-A-Za-z ]+", expr):
        return "cron 表达式包含非法字符"
    return None


def validate_file_mode(v):
    try:
        m = int(v, 8)
    except ValueError:
        return "请输入八进制权限（如 0644 或 0755）"
    return None if 0 <= m <= 0o777 else "权限范围应为 0000-0777"


def normalize_deploy_type(raw):
    value = str(raw).strip().lower()
    if value in ("1", "dir", "frontend"):
        return "dir"
    if value in ("2", "file", "backend"):
        return "file"
    return None


def infer_file_asset_default(deploy_path, repo):
    p = Path(deploy_path)
    if p.suffix:
        return f"{p.stem}-v{{version}}{p.suffix}"
    if p.name:
        return f"{p.name}-v{{version}}"
    return f"{repo}-v{{version}}"


def infer_file_mode_default(deploy_path):
    if Path(deploy_path).suffix.lower() in (".jar", ".war", ".zip", ".gz", ".tgz"):
        return "0644"
    return "0755"


def cmd_init(home, args):
    home.ensure()
    existing = set(home.project_names())

    def validate_name(v):
        if not NAME_RE.match(v):
            return "只能包含字母、数字、. _ -"
        if v in existing and not args.overwrite:
            return "项目已存在（使用 --overwrite 覆盖）"
        return None

    if getattr(args, "deploy_type", None):
        deploy_type = normalize_deploy_type(args.deploy_type)
    else:
        print("请选择部署类型：")
        print("  1) 前端静态站点（解压 .tar.gz 目录包，原子切换 nginx 软链）")
        print("  2) 后端服务（单文件如 Spring Boot JAR / 二进制，切软链 + 重启 + 健康检查）")
        raw_type = ask(
            "请选择 [1/2]",
            "1",
            lambda v: None if normalize_deploy_type(v) else "请输入 1/2（或 frontend/backend、dir/file）",
        )
        deploy_type = normalize_deploy_type(raw_type)

    name = args.name if args.name and not validate_name(args.name) else ask("项目名称", validate=validate_name)
    repo_input = ask("GitHub 仓库（owner/repo 或 owner）")
    if "/" in repo_input:
        parts = [part.strip() for part in repo_input.split("/", 1)]
        if parts[0] and parts[1] and "/" not in parts[1]:
            owner, repo = parts
        else:
            owner = parts[0] or ask("GitHub owner")
            repo = ask("GitHub repo", parts[1] or None)
    else:
        owner = repo_input
        repo = ask("GitHub repo")

    def prompt_deploy_path(prompt_text):
        while True:
            raw_path = ask(
                prompt_text,
                validate=lambda v: None if os.path.isabs(os.path.expanduser(v)) else "请填写绝对路径",
            )
            expanded = os.path.expanduser(raw_path)
            errors, warnings = check_deploy_path(expanded, deploy_type)
            for w in warnings:
                print(f"  警告：{w}")
            if not errors:
                return expanded
            for e in errors:
                print(f"  错误：{e}")
            if input("  仍然使用该配置（稍后自行授权）？[y/N]: ").strip().lower() in ("y", "yes"):
                return expanded

    cfg = {
        "type": deploy_type,
        "owner": owner,
        "repo": repo,
    }

    if deploy_type == "dir":
        print("\n--- 前端静态站点配置 ---")
        cfg["deploy_path"] = prompt_deploy_path("部署目录（nginx root，将被替换为软链）")
        tag = ask("release tag 模板", "v{version}", lambda v: None if "{version}" in v else "需包含 {version}")
        asset = ask("前端压缩包文件名模板", DEFAULTS["asset"], lambda v: None if "{version}" in v else "需包含 {version}")
        cron = ask("cron 检查频率", DEFAULTS["cron"], validate_cron)
        keep = int(ask("保留历史版本数", DEFAULTS["keep"], lambda v: None if v.isdigit() and int(v) >= 1 else "请输入正整数"))
        cfg.update({
            "cron": cron,
            "tag": tag,
            "asset": asset,
            "keep": keep,
        })
    else:
        print("\n--- 后端服务配置 ---")
        deploy_path = prompt_deploy_path("部署文件路径（如 /opt/apps/keylime/keylime.jar，将被替换为软链）")
        tag = ask("release tag 模板", "v{version}", lambda v: None if "{version}" in v else "需包含 {version}")
        default_asset = infer_file_asset_default(deploy_path, repo)
        asset = ask("产物文件名模板", default_asset, lambda v: None if "{version}" in v else "需包含 {version}")
        default_mode = infer_file_mode_default(deploy_path)
        file_mode = ask("文件权限（JAR 用 0644，二进制用 0755）", default_mode, validate_file_mode)

        service = ask_optional(
            "systemd 服务名（留空跳过，如 keylime）",
            validate=lambda v: None if SERVICE_RE.match(v) else "包含非法字符",
        )
        post_deploy = ""
        if service:
            svc_errors, svc_warnings = check_service_permission(service)
            for w in svc_warnings:
                print(f"  警告：{w}")
            for e in svc_errors:
                print(f"  错误：{e}")
        else:
            post_deploy = ask_optional("自定义重启/部署后命令（留空跳过）")

        health_url = ask_optional("健康检查 URL（留空跳过，如 http://127.0.0.1:8088/api/v1/auth/test）")
        health_timeout = int(
            ask("健康检查超时秒数", DEFAULTS["health_timeout"], lambda v: None if v.isdigit() and int(v) >= 1 else "请输入正整数")
        ) if health_url else None

        cron = ask("cron 检查频率", DEFAULTS["cron"], validate_cron)
        keep = int(ask("保留历史版本数", DEFAULTS["keep"], lambda v: None if v.isdigit() and int(v) >= 1 else "请输入正整数"))
        cfg.update({
            "deploy_path": deploy_path,
            "cron": cron,
            "tag": tag,
            "asset": asset,
            "keep": keep,
            "file_mode": format(int(file_mode, 8), "04o"),
        })
        if service:
            cfg["service"] = service
        if post_deploy:
            cfg["post_deploy"] = post_deploy
        if health_url:
            cfg["health_url"] = health_url
            cfg["health_timeout"] = health_timeout

    path = home.projects / f"{name}.ini"
    write_config(path, cfg)
    print(f"已写入 {path}")

    full_cfg = dict(DEFAULTS)
    full_cfg.update(cfg)
    try:
        latest = fetch_latest_version(full_cfg)
        print(f"检查通过：最新版本 {latest}，包地址 {asset_url(full_cfg, latest)}")
    except Exception as e:
        print(f"警告：无法获取 latest.json（{e}），请检查 owner/repo")

    if input("现在同步 cron 任务？[Y/n]: ").strip().lower() in ("", "y", "yes"):
        cron_sync(home)
    return 0


def cmd_list(home, args):
    names = home.project_names()
    if not names:
        print(f"暂无项目（{home.projects}）")
        return 0
    rows = [("NAME", "TYPE", "REPO", "VERSION", "SERVICE", "DEPLOYED_AT", "DEPLOY_PATH")]
    for name in names:
        cfg = home.load_project(name)
        st = home.load_state(name)
        rows.append((
            name, cfg["type"], f"{cfg['owner']}/{cfg['repo']}",
            st.get("version", "-"), cfg["service"] or "-",
            st.get("deployed_at", "-"), str(cfg["deploy_path"]),
        ))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    return 0


def cmd_run(home, args):
    if args.all:
        names = home.project_names()
    elif args.names:
        names = args.names
    else:
        print("请指定项目名称或使用 --all", file=sys.stderr)
        return 2
    ok = True
    for name in names:
        ok &= run_project(home, name, force=args.force, dry_run=args.dry_run)
    return 0 if ok else 1


def cmd_rollback(home, args):
    cfg = home.load_project(args.name)
    with ProjectLock(home, args.name) as acquired:
        if not acquired:
            print("已有任务在运行，请稍后再试", file=sys.stderr)
            return 1
        releases = list_releases(cfg["deploy_path"])
        state = home.load_state(args.name)
        current = state.get("version")
        if args.version:
            target = args.version.lstrip("vV")
        else:
            older = [p.name for p in releases if current and version_key(p.name) < version_key(current)]
            if not older:
                print(f"没有可回滚的旧版本，可用版本: {', '.join(p.name for p in releases) or '无'}", file=sys.stderr)
                return 1
            target = older[-1]
        target_dir = releases_dir(cfg["deploy_path"]) / target
        target_path = release_target(cfg, target_dir)
        if not target_path.exists():
            print(f"版本 {target} 不存在，可用版本: {', '.join(p.name for p in releases) or '无'}", file=sys.stderr)
            return 1
        prev_target = current_target(cfg["deploy_path"])
        try:
            activate_with_rollback(cfg, target, target_path, prev_target)
        except Exception as e:
            log(f"回滚至 {target} 失败: {e}", args.name)
            return 1
        home.save_state(args.name, {
            "version": target,
            "previous": current,
            "deployed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "rolled_back": True,
        })
        log(f"已回滚到 {target}（自动更新会在有更高版本发布时再次升级）", args.name)
    return 0


def cron_lines(home):
    script = shlex.quote(str(Path(__file__).resolve()))
    python = shlex.quote(sys.executable)
    root = shlex.quote(str(home.root))
    lines = [CRON_BEGIN]
    for name in home.project_names():
        cfg = home.load_project(name)
        logf = shlex.quote(str(home.logs / f"{name}.log"))
        cmd = f"{python} {script} --home {root} run {shlex.quote(name)} >> {logf} 2>&1"
        lines.append(f"{cfg['cron']} {cmd.replace('%', chr(92) + '%')}")
    lines.append(CRON_END)
    return lines


def read_crontab():
    res = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
    return res.stdout if res.returncode == 0 else ""


def cron_sync(home):
    home.ensure()
    current = read_crontab().splitlines()
    kept, inside = [], False
    for line in current:
        if line.strip() == CRON_BEGIN:
            inside = True
        elif line.strip() == CRON_END:
            inside = False
        elif not inside:
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    block = cron_lines(home) if home.project_names() else []
    new = "\n".join(kept + ([""] if kept and block else []) + block) + "\n"
    subprocess.run(["crontab", "-"], input=new, encoding="utf-8", check=True)
    print(f"已同步 {len(block) - 2 if block else 0} 个 cron 任务到当前用户 crontab")


def cmd_cron(home, args):
    if args.action == "show":
        print("\n".join(cron_lines(home)))
    else:
        cron_sync(home)
    return 0


def cmd_remove(home, args):
    path = home.projects / f"{args.name}.ini"
    if not path.is_file():
        print(f"项目不存在: {args.name}", file=sys.stderr)
        return 1
    path.unlink()
    try:
        (home.state / f"{args.name}.json").unlink()
    except FileNotFoundError:
        pass
    print(f"已删除项目配置 {path}（部署目录和历史版本未改动）")
    cron_sync(home)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="shipit", description="基于 GitHub release asset 的轻量前后端自动部署工具")
    p.add_argument("--home", default=None, help="配置目录（默认 $SHIPIT_HOME，root 为 /etc/shipit，否则 ~/.config/shipit）")
    sub = p.add_subparsers(dest="cmd")
    sub.required = True

    s = sub.add_parser("init", help="交互式创建项目配置")
    s.add_argument("name", nargs="?")
    s.add_argument(
        "--type",
        dest="deploy_type",
        choices=["dir", "file", "frontend", "backend"],
        default=None,
        help="部署类型（frontend/dir 为前端静态站点，backend/file 为后端单文件）",
    )
    s.add_argument("--overwrite", action="store_true", help="覆盖同名项目")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("list", help="列出项目")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("run", help="检查并部署（手动触发 / cron 调用）")
    s.add_argument("names", nargs="*")
    s.add_argument("--all", action="store_true", help="所有项目")
    s.add_argument("--force", action="store_true", help="即使版本未更新也重新部署")
    s.add_argument("--dry-run", action="store_true", help="只检查不部署")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("rollback", help="回滚到上一个或指定版本")
    s.add_argument("name")
    s.add_argument("version", nargs="?")
    s.set_defaults(func=cmd_rollback)

    s = sub.add_parser("cron", help="管理 cron 任务")
    s.add_argument("action", choices=["sync", "show"])
    s.set_defaults(func=cmd_cron)

    s = sub.add_parser("remove", help="删除项目配置并同步 cron")
    s.add_argument("name")
    s.set_defaults(func=cmd_remove)

    args = p.parse_args(argv)
    home = Home(args.home or default_home())
    home.ensure()
    try:
        return args.func(home, args)
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
