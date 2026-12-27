# Shipit

基于 GitHub Release asset 的轻量前后端自动部署工具。单文件、仅依赖 Python 3.6+ 标准库（兼容 CentOS 7 自带的 Python 3.6.8）。

## 工作流程

1. 拉取 `https://github.com/<owner>/<repo>/releases/latest/download/latest.json`，读取 `version`（可选读取 `sha256`）
2. 与已部署版本比较；若版本更新且不等于上次失败的 `failed_version`，则下载 `releases/download/<tag>/<asset>`
3. 若 `latest.json` 含 `sha256`，自动校验产物完整性；校验失败则在切换前直接终止
4. 按部署类型落盘到 `<部署路径同级>/.<名称>.releases/<version>/`：
   - `type = dir`（前端）：安全解压 `.tar.gz` 到版本目录，原子切换目录软链，nginx 无需 reload
   - `type = file`（后端）：将单文件产物（如 Spring Boot JAR / 二进制）保存到 `<version>/<文件名>`，原子切换文件软链
5. 若配置了 `service` / `post_deploy` / `health_url`，依次重启服务、执行部署后命令并轮询健康检查；若失败则**自动切回旧版软链并恢复服务**，同时在 `state/<name>.json` 记录 `failed_version`，防止 cron 反复重启故障版本
6. 保留最近 N 个版本，其余清理

首次部署时，若部署路径已是普通目录或文件，会被移到 `.<名称>.releases/pre-shipit-<时间>/` 保留，不会删除。

## 安装

```sh
sudo install -m 755 shipit.py /usr/local/bin/shipit
```

## 使用

```sh
shipit init [name] [--type frontend|backend]  # 交互式创建配置（前后端向导分离，可选同步 cron）
shipit list              # 列出项目、类型、服务与已部署版本
shipit run keylime-api   # 手动触发
shipit run --all         # 所有项目
shipit run keylime-api --dry-run / --force
shipit rollback keylime-api [0.3.1]   # 回滚到上一个或指定版本（后端会自动重启并做健康检查）
shipit cron show         # 预览 cron 条目
shipit cron sync         # 同步到当前用户 crontab（只管理 shipit 标记块）
shipit remove keylime-api             # 删除项目配置并同步 cron
```

## 目录

配置根目录：`--home` > `$SHIPIT_HOME` > `/etc/shipit`（root）> `~/.config/shipit`

```
projects/<name>.ini    项目配置
state/<name>.json      已部署版本与 failed_version 状态（程序维护）
logs/<name>.log        cron 运行日志
locks/<name>.lock      防止并发执行
```

## 配置示例

### 前端（目录包 + 软链）

```ini
[project]
type = dir
owner = lonisletend
repo = keylime-client-next
deploy_path = /srv/www/keylime/html
cron = */10 * * * *
tag = v{version}
asset = dist-v{version}.tar.gz
keep = 5
```

> 现有未指定 `type` 的前端配置默认视为 `type = dir`，完全向后兼容。

### 后端（Spring Boot Fat JAR + systemd + 健康检查 + 自动回滚）

```ini
[project]
type = file
owner = lonisletend
repo = keylime-server
deploy_path = /opt/apps/keylime/keylime.jar
cron = */10 * * * *
tag = v{version}
asset = keylime-v{version}.jar
service = keylime
health_url = http://127.0.0.1:8088/api/v1/auth/test
health_timeout = 60
file_mode = 0644
keep = 5
```

支持的可选字段：
- `type`：`dir`（默认）或 `file`
- `service`：`systemd` 服务名（root 直接执行 `systemctl`，非 root 使用 `sudo -n systemctl`）
- `post_deploy`：自定义部署后命令（支持 `{version}`、`{deploy_path}`、`{target}` 占位符，已自动 shell 转义）
- `health_url`：HTTP 健康检查地址（返回 2xx/3xx 视为通过）；未配置 `health_url` 但配置了 `service` 时，会等待 2 秒后校验 `systemctl is-active`
- `health_timeout`：健康检查超时秒数（默认 `60`）
- `file_mode`：`type = file` 时的八进制文件权限（默认 `0644`，可执行二进制可设为 `0755`）

## latest.json 格式

```json
{
  "version": "0.3.2",
  "tag": "v0.3.2",
  "asset": "keylime-v0.3.2.jar",
  "sha256": "<可选，产物 SHA-256 十六进制摘要>"
}
```

## 权限

### 前端目录权限

shipit 需要对部署目录的**父目录**有写权限，nginx 只需读权限。推荐用一个专属目录，一次性授权后以普通用户运行，无需 sudo：

```sh
sudo mkdir -p /srv/www/keylime && sudo chown $USER: /srv/www/keylime
# deploy_path = /srv/www/keylime/html，nginx root 指向同一路径
```

`init` 和 `run` 会检查写权限（不满足时 `run` 在下载前即退出），并对以下情况给出修复命令：
- 路径上存在 nginx 无法进入的目录（缺少 `o+x`）
- SELinux enforcing 且目录类型不是 `httpd_sys_content_t`

### 后端服务免密重启（非 root 用户）

当以普通用户（如 `lonisletend`）运行 cron 且配置了 `service = keylime` 时，只需一次性授予最小化的 `sudoers` 权限：

```sh
echo 'lonisletend ALL=(root) NOPASSWD: /usr/bin/systemctl restart keylime, /usr/bin/systemctl is-active keylime' | sudo tee /etc/sudoers.d/shipit-keylime && sudo chmod 440 /etc/sudoers.d/shipit-keylime
```
