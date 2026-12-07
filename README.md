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
192.168.1.101,192.168.1.102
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
| `REC_KEY` | **通话录音加密主密钥**，见下节。不设置则录音功能自动禁用 | 无 |

> 升级提示：早期镜像未设置 `DATA_DIR`，容器重建会丢数据。当前 Dockerfile 已固定为 `/data`，
> 请确保卷挂载到该路径。

## 数据持久化

| 路径 | 说明 |
|------|------|
| `/data` | 数据库和配置文件 |
| `/data/recordings/<设备ID>/` | 通话录音密文（`.amr.enc`），按设备分目录 |

## 通话录音

设备能把通话录音 POST 到面板，面板加密后存本机，不自动清理。

### ⚠️ `REC_KEY` 是唯一解密凭据

> **这一节是整个项目里最需要认真对待的部分。**
>
> 录音使用 **AES-256-GCM** 加密后落盘，密钥只存在于环境变量 `REC_KEY` 中。
> 数据库里没有密钥，程序里没有默认密钥，**也没有任何后门或找回途径**。
>
> **`REC_KEY` 一旦丢失或填错，历史录音将永久无法解密。**
> 这不是设计缺陷，是加密的应有之义——如果密钥能找回，加密就等于没有。
>
> 后果具体是什么：磁盘上 `recordings/` 目录里的文件还在，但全是无法还原的
> 密文二进制。换新密钥也解不开旧文件，因为每个文件都是用旧密钥加密的。
>
> **务必做到：**
> 1. **生成后立刻备份 `REC_KEY` 到密码管理器**，不要只留在 `docker-compose.yml` 里。
> 2. 备份一份 `docker-compose.yml`（含 `REC_KEY`）到离线位置或加密存储。
> 3. 定期确认备份可用——没有备份的密钥，等同于随时会丢的密钥。
> 4. **不要把 `REC_KEY` 提交到 Git，不要发到聊天工具里。**

### 生成密钥

```bash
# 方式一：64 位 hex（推荐）
python3 -c "import secrets; print(secrets.token_hex(32))"

# 方式二：任意口令，面板会用 SHA-256 派生实际密钥
#        （不推荐：口令熵通常远低于随机 32 字节）
```

写入 `docker-compose.yml`：

```yaml
services:
  panel:
    environment:
      - TZ=Asia/Shanghai
      - DATA_DIR=/data
      - REC_KEY=把上面生成的字符串粘在这里
```

或源码运行：

```bash
export REC_KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
```

**没设置 `REC_KEY` 时**：面板正常启动，录音相关功能关闭，设备上报的录音会被拒绝并记录 WARN 日志。通话记录、短信功能不受影响。

### 设备端配置

在设备的「设备管理后台 → 推送设置」里：

1. **录音上报地址**（`telRecordUrl`）填 `http://<面板IP>:34567/webhook`
2. 勾选事件 **695**（录音上报成功）、**696**（录音上报失败）
3. 与短信推送共用同一个地址即可，面板按 `Content-Type` 自动区分

### 上报协议（实测）

设备用 `multipart/form-data` 上传音频，只有一个 part：

```
Content-Type: multipart/form-data; boundary=!LvYouTiGf93TebY9z!

--!LvYouTiGf93TebY9z!
Content-Disposition: form-data; name="media"; filename="1796684313.amr"

<AMR-NB 二进制，魔数 #!AMR\n>
--!LvYouTiGf93TebY9z!--
```

关键点：

- 字段名固定为 `media`，没有别的元数据字段
- **`filename` 的数字部分就是 `telStartTs`**，靠它关联到具体通话
- **报文本身不含设备 ID**。面板先用来源 IP 反查设备；查不到时，
  用 `telStartTs` 反查通话记录里的 `device_id`（设备换 IP 也不会认错）
- 音频是 **AMR-NB**（运营商电话录音的常见格式），不是 MP3/WAV

### 落盘与读取

```
/data/recordings/<device_id>/<telStartTs>.amr.enc
```

密文格式：

```
"REC1" (4字节魔数) + nonce (12字节，每文件随机) + AES-GCM 密文+认证标签
```

- 每个文件独立随机 `nonce`，不存在 nonce 复用风险
- 写入采用「临时文件 → fsync → rename」原子操作，断电不会留半截文件
- GCM 认证标签保证密文被篡改时解密会失败，而不是返回错误数据

通过 API 读取时在服务端解密并返回 `audio/amr`：

```bash
curl -H "X-API-Key: <你的API密钥>" \
  http://<面板IP>:34567/api/calls/14/recording -o call.amr
```

### 关于播放

**浏览器普遍不支持 AMR 原生播放。** 面板的「▶ 播放」按钮在 Chrome/Firefox/Safari
上大概率会提示下载，这是格式限制不是故障。用 VLC / PotPlayer / ffplay 打开即可。

需要网页内直接播放的话，需要接入 ffmpeg 转码为 MP3/Opus，当前未实现。

### 不自动清理

录音**永不自动删除**。磁盘占用会随通话量持续增长，请自行规划容量或定期归档。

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
