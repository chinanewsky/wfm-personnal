# wfm-personnal · Web 云文件管理器 v8.1.1 个人版

一个基于 Go 的单文件 Web 应用：**文件管理器 + 博客知识库**二合一。无外部依赖，下载对应平台的二进制即可运行，也提供 Docker 镜像。

---

## 功能概览

- **文件管理**：浏览、上传（支持文件夹拖放上传）、下载、删除、重命名、移动/复制、在线预览
- **断点续传**：分片上传，分片大小可配置（1~1024 MB）
- **双角色登录**：管理员（全部权限）/ 访客（仅查看与下载，可关闭）
- **博客知识库**：独立数据目录，内含 `blog.db`、`uploads`、`auto_backup`
- **索引缓存**：上传/索引目录独立挂载，便于持久化与备份

---

## 一、下载

### 1.1 可执行文件（本仓库 [Releases](https://github.com/chinanewsky/wfm-personnal/releases)）

| 文件名 | 适用平台 | 说明 |
| --- | --- | --- |
| `webfilemanager-windows-amd64-v8.1.1.exe` | Windows x64 | 命令行版，终端运行 |
| `webfilemanager-windows-gui-amd64-v8.1.1.exe` | Windows x64 | 图形界面版，双击运行 |
| `webfilemanager-linux-amd64-v8.1.1` | Linux x86_64 | 通用服务器 |
| `webfilemanager-linux-arm64-v8.1.1` | Linux ARM64 | 树莓派 4/5、ARM 云服务器 |
| `webfilemanager-linux-armhf-v8.1.1` | Linux ARM 32 位（硬浮点） | 旧款 ARM 设备 |
| `webfilemanager-darwin-amd64-v8.1.1` | macOS Intel | Intel 芯片 Mac |
| `webfilemanager-darwin-arm64-v8.1.1` | macOS Apple Silicon | M 系列芯片 Mac |

> Linux / macOS 下载后需先赋权：`chmod +x webfilemanager-xxx-v8.1.1`

### 1.2 Docker 镜像

```bash
docker pull ghcr.io/chinanewsky/webfilemanager:linux-amd64-v8.1.1
```

镜像仅提供 **linux-amd64** 版本；其他架构请使用上表的二进制自行打包。GHCR 仓库若为私有，需先 `docker login ghcr.io -u <你的GitHub用户名>` 并使用具备 `read:packages` 权限的 PAT。

---

## 二、快速开始

### 2.1 Docker 部署（推荐）
**一行命令下载docker-compose.yml并启动**
```
mkdir wfm-personnal && cd wfm-personnal && curl -O https://raw.githubusercontent.com/chinanewsky/wfm-personnal/main/docker-compose.yml && docker compose up -d
```


**一行命令启动：**

```bash
docker run -d \
  --name webfilemanager \
  --restart unless-stopped \
  -p 65516:65516 \
  -e WEBFM_ADMIN_PASSWORD='<你的强密码>' \
  -e WEBFM_GUEST_PASSWORD='' \
  -v $(pwd)/data:/data \
  -v $(pwd)/database:/database \
  -v $(pwd)/logs:/logs \
  -v $(pwd)/blogdata:/blogdata \
  ghcr.io/chinanewsky/webfilemanager:linux-amd64-v8.1.1 \
  -d /data -u /database -l /logs -p 65516 -b /blogdata
```

浏览器打开 `http://<服务器IP>:65516`，用管理员密码登录。

**docker-compose.yml：**

```yaml
services:
  webfilemanager:
    image: ghcr.io/chinanewsky/webfilemanager:linux-amd64-v8.1.1
    container_name: webfilemanager
    environment:
      WEBFM_ADMIN_PASSWORD: "Aa123456."   # 必改；留空则每次启动随机生成
      WEBFM_GUEST_PASSWORD: "Bb123456."              # 留空 = 关闭访客登录
      TZ: "Asia/Shanghai"
    command: ["-d", "/data", "-u", "/database", "-l", "/logs", "-p", "65516", "-b", "/blogdata"]
    ports:
      - "65500:65516"
    volumes:
      - ./data:/data                #  上传文件目录，如使用已有文件目录，修改./data路径即可
      - ./database:/database        #  数据库目录
      - ./logs:/logs                #  日志目录
      - ./blogdata:/blogdata        #  博客数据目录
      - /usr/share/zoneinfo:/usr/share/zoneinfo:ro
```

启动：`docker compose up -d`；查看日志：`docker logs -f webfilemanager`。

> **安全建议**：上方示例将 65516 直接暴露到公网。生产环境建议改为 `127.0.0.1:65516:65516`，前面挂 Nginx / Caddy 做 HTTPS 反代，仅由反代对外提供服务。

### 2.2 二进制直接运行

**Linux / macOS：**

```bash
chmod +x webfilemanager-linux-amd64-v8.1.1
mkdir -p data database logs blogdata

./webfilemanager-linux-amd64-v8.1.1 \
  -d ./data \
  -u ./database \
  -l ./logs \
  -b ./blogdata \
  -p 65516 \
  -w '<你的强密码>' \
  -g ''
```

**Windows（命令行版）：**

```powershell
.\webfilemanager-windows-amd64-v8.1.1.exe -d .\data -u .\database -l .\logs -b .\blogdata -p 65516 -w "<你的强密码>"
```

加 `-o` 可在启动后自动打开浏览器；GUI 版直接双击 `webfilemanager-windows-gui-amd64-v8.1.1.exe` 即可。

后台运行（Linux）：

```bash
nohup ./webfilemanager-linux-amd64-v8.1.1 -d ./data -u ./database -l ./logs -b ./blogdata -p 65516 -w '<你的强密码>' > /dev/null 2>&1 &
```

---

## 三、命令行参数

运行 `webfilemanager -h` 可查看帮助。完整参数如下：

| 参数 | 长参数 | 说明 | 默认值 |
| --- | --- | --- | --- |
| `-h` | `--help` | 显示帮助并退出 | — |
| `-d` | `--working-dir DIR` | 工作目录（文件服务根目录） | 当前目录 |
| `-l` | `--log-dir DIR` | 日志目录 | 当前目录 |
| `-p` | `--port PORT` | 监听端口 | `65516` |
| `-w` | `--admin-password PW` | 管理员密码（全部权限），也可由 `WEBFM_ADMIN_PASSWORD` 设置 | — |
| `-g` | `--guest-password PW` | 访客密码（仅查看/下载），也可由 `WEBFM_GUEST_PASSWORD` 设置；留空关闭访客登录 | — |
| `-u` | `--upload-cache-dir DIR` | 上传缓存/索引目录，其下自动创建 `.upload_cache` 子目录 | `<working-dir>/.upload_cache` |
| `-b` | `--blog-data-dir DIR` | 博客知识库目录，内含 `blog.db` / `uploads` / `auto_backup` | `<working-dir>/.blogdata` |
| `-c` | `--chunk-size MB` | 断点续传分片大小，范围 1~1024 | `5` |
| `-o` | `--open-browser` | 启动后自动打开浏览器 | 关闭 |
| `-D` | `--debug` | 调试日志（打印扫描/建库/锁相关详情） | 关闭 |

### 环境变量

| 变量名 | 说明 |
| --- | --- |
| `WEBFM_ADMIN_PASSWORD` | 管理员密码；命令行 `-w` 优先级更高。**留空则每次启动随机生成一次性密码，重启即失效** |
| `WEBFM_GUEST_PASSWORD` | 访客密码；留空关闭访客登录 |
| `WEBFM_BLOG_DB` | 直接指定博客数据库文件路径（替代 `-b` 中的 `blog.db`） |
| `TZ` | 时区，例如 `Asia/Shanghai` |

---

## 四、数据目录说明

推荐把以下四个目录分别持久化，升级时只换二进制/镜像，数据不丢：

| 目录 | 参数 | 内容 |
| --- | --- | --- |
| `data/` | `-d` | 用户文件根目录 |
| `database/` | `-u` | 上传缓存与索引库（`.upload_cache/`） |
| `logs/` | `-l` | 运行日志 `file_manager.log` |
| `blogdata/` | `-b` | 博客数据：`blog.db` / `uploads` / `auto_backup` |

升级步骤：停止容器/进程 → 替换镜像或二进制 → 用**相同目录参数**重新启动。

---

## 五、登录与权限

- **管理员**：使用 `-w` / `WEBFM_ADMIN_PASSWORD` 设置的密码，拥有全部权限（上传、删除、管理博客等）。
- **访客**：使用 `-g` / `WEBFM_GUEST_PASSWORD` 设置的密码，仅能查看与下载。留空即关闭访客入口。
- **忘记密码**：直接重启并传入新密码即可；密码不写死在数据库中，不会破坏已有文件与博客数据。

---

## 六、常见问题

**Q：访问不了页面？**
1. 确认进程在跑：`docker ps` 或 `ps aux | grep webfilemanager`；
2. 看日志：`docker logs webfilemanager` 或 `logs/file_manager.log`；
3. 确认端口未被占用：`-p` 指定其他端口。

**Q：上传大文件失败？**
提高 `-c` 分片大小（如 `-c 20`），并确认反代（Nginx/Caddy）未限制请求体大小。

**Q：Docker 部署后数据在哪？**
全部在 compose 文件同级的 `data/`、`database/`、`logs/`、`blogdata/` 四个目录，备份这四个目录即可完整迁移。

**Q：ARM 设备能跑 Docker 镜像吗？**
不能直接用 `linux-amd64` 镜像。请下载 `linux-arm64` 或 `linux-armhf` 二进制直接运行，或自行 `docker build` 对应架构镜像。

---

## 七、版本说明

当前发布版本 **v8.1.1**（文件管理器 + 博客）。使用问题可在本仓库提 Issue。
