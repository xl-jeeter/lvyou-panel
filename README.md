# LvYou Panel - 绿微设备群控管理系统

局域网内绿微 4G 路由器设备的集中管理面板。

## 功能

- 🖥 **实时控制面板** — 设备在线状态、信号强度、SIM 卡信息
- 📩 **短信管理** — 收发短信记录缓存、搜索过滤、发送短信
- 📞 **通话记录** — 呼入/呼出日志
- ⚙️ **设备管理** — 添加/删除设备、自动 token 计算
- 📱 **自适应界面** — 手机/PC 双端适配
- 📡 **Webhook 推送** — 设备主动推送短信到面板缓存

## 快速开始

### 使用 Docker（推荐）

```bash
docker run -d \
  --name lvyou-panel \
  -p 34567:34567 \
  -v /path/to/data:/data \
  -e TZ=Asia/Shanghai \
  xilianghe/lvyou-panel:latest
```

### 使用 Docker Compose

创建 `docker-compose.yml`：

```yaml
version: "3.9"
services:
  panel:
    image: xilianghe/lvyou-panel:latest
    container_name: device-panel
    restart: unless-stopped
    ports:
      - "34567:34567"
    volumes:
      - ./data:/data
    environment:
      - TZ=Asia/Shanghai
```

然后运行：

```bash
docker compose up -d
```

### 从源码安装

```bash
git clone https://github.com/xl-jeeter/lvyou-panel.git
cd lvyou-panel
chmod +x install.sh
sudo ./install.sh install
```

## 访问

默认端口 **34567**，访问 `http://<机器IP>:34567`

### 首次启动与 API 密钥

首次启动时服务会自动生成一个随机 API 密钥，并打印到日志：

```bash
docker logs lvyou-panel 2>&1 | grep -A1 "首次部署"
```

会看到类似输出，第二行就是密钥：

```
首次部署：已自动生成 API 密钥，请立即保存（只显示一次）：
    5wxWc2xmnpuy9oSLYFB5jLh6oQwTaj8sQXJ_PIhrzho
```

把密钥填进前端「设置」页。此后所有接口请求都需要携带 `X-API-Key` 请求头。

> 密钥只接受请求头传递，不支持 `?api_key=` 查询参数。
> 无密钥时接口返回 503（尚未初始化）或 401（密钥不匹配），不会再放行。

如果密钥丢失，删除数据库中的 `api_key` 配置项后重启，会自动重新生成。

## 设备配置

添加设备后，在设备 Web 后台（`http://设备IP/mgr`）的「快捷转发配置」中选择「**WEB接口URL**」（模式值 `90`），URL 填 `http://<面板IP>:34567/webhook`，即可实现短信自动推送缓存。

> ⚠️ **不要选「开发者模式」**。实测绿微 X31（`X31v162 M5`）的开发者模式点开后只有一段说明文字，**没有任何 URL 输入框**，且提示"保存后所有配置信息将丢失"。真正能填第三方推送地址的是「WEB接口URL」。

设备收到短信后会立刻 POST 到该地址，报文形如：

```
p={"type":"sms","bd":"短信正文","ph":"+8613800138000","tm":"1796633457",
   "slt":"1","dId":"a1b2c3d4e5f6","msIsdn":"13800138000","scName":"淮安移动","cc":""}
```

字段：`bd`=正文、`ph`=对端号码、`tm`=**秒级**时间戳、`slt`=卡槽、`dId`=设备 ID、`msIsdn`=本机 SIM 号码、`scName`=运营商。面板已内置归一化，同时兼容旧固件 `type=501/502` 的 `phNum`/`smsBd`/`smsTs` 格式。

> 设备需要**先添加到面板**，Webhook 推送才会入库。未注册设备推送会返回 400。
>
> **卡槽的网络必须开启**：如果设备 `stat` 返回的 `simNet` 是 `[False, False]`，SIM 卡虽然有信号也收不到短信，需要先在管理页把「流量联网」设为开启。

### Webhook 来源白名单

默认放行所有来源 IP，启动日志会打印 WARN 提醒。建议收紧：

在前端「设置」页或直接写数据库配置项 `webhook_ips`，值为逗号分隔的 IP 列表：

```
192.168.50.101,192.168.50.102
```

配置后，不在名单里的来源推送会返回 403。

## 运维命令

```bash
# 查看服务状态
docker ps | grep device-panel

# 查看日志
docker logs device-panel --tail=100

# 重启服务
docker restart device-panel

# 停止服务
docker stop device-panel

# 更新镜像
docker pull xilianghe/lvyou-panel:latest
docker compose up -d
```

## 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `TZ` | 时区 | `Asia/Shanghai` |
| `DATA_DIR` | 数据目录，存放 SQLite 数据库与配置 | 容器内 `/data`，源码运行时为项目下 `data/` |

> 升级提示：早期镜像未设置 `DATA_DIR`，容器重建会丢数据。当前 Dockerfile 已固定为 `/data`，
> 请确保卷挂载到该路径。

## 数据持久化

| 路径 | 说明 |
|------|------|
| `/data` | 数据库和配置文件 |

## 健康检查

`GET /api/health` 无需认证，返回 200，可用于容器探针：

```yaml
healthcheck:
  test: ["CMD", "curl", "-fsS", "http://127.0.0.1:34567/api/health"]
  interval: 30s
  timeout: 5s
  retries: 3
```

## 升级

从早期版本升级前，**先备份 `/data` 目录**。升级过程中会执行数据库迁移（短信表去重并建唯一索引）。

不兼容变更与完整变更记录见 [CHANGELOG.md](CHANGELOG.md)。

## 技术栈

- **后端**: Python 3.12 + FastAPI + Uvicorn
- **数据库**: SQLite (aiosqlite)
- **前端**: 原生 HTML/CSS/JavaScript
- **容器**: Docker

## 许可证

[MIT License](LICENSE)

## 链接

- [GitHub](https://github.com/xl-jeeter/lvyou-panel)
- [Docker Hub](https://hub.docker.com/r/xilianghe/lvyou-panel)
