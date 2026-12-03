# Clash VPS Bootstrap

在一台 Debian VPS 上部署一个 sing-box VLESS + REALITY 节点，交付可直接导入 Clash Verge 的订阅地址。部署程序会在发起 SSH 的电脑上重新下载订阅，并通过 Mihomo 验证代理实际出口。

## 交给 AI 部署

把本仓库链接和下面这段任务发给 AI。通过私下的部署会话提供目标主机和 SSH 接入信息。

> 读取 AGENTS.md 和 README.md，按照仓库脚本在我提供的 VPS 上部署。验证公网订阅可以下载、导入后代理出口与 VPS 相符，再把订阅地址私下交给我。

## 部署条件

- VPS 使用 Debian 12 或 13 和 systemd。提供 root SSH 或具备非交互 sudo 权限的管理员 SSH。
- 云防火墙和系统防火墙允许入站 TCP 443 和 9090，分别用于代理和订阅。可以指定其他空闲端口。
- 发起部署的电脑有 Python 3.9 或更新版本、OpenSSH 和 curl。程序使用本机已有的 Mihomo 或 Clash Verge 自带内核。两者都未安装时，会在支持的 macOS 和 Linux 平台下载固定版本并校验 SHA256，验收完自动清理。
- 确认 SSH 主机指纹。首次使用时，可以先在云厂商终端执行以下命令，再和本机 SSH 首次连接显示的指纹核对。

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

## 执行

在克隆下来的仓库目录运行。示例主机名请替换为本次授权的目标。

```bash
python3 deploy.py root@vpn.example.com
```

通过不同 SSH 端口登录，或 SSH 入口与公网代理地址不同时，可以使用：

```bash
python3 deploy.py admin@ssh.example.com --sudo --ssh-port 2222 --host vpn.example.com
```

默认订阅使用 HTTP 和随机私有路径，适用于和现有 HTTP 客户端兼容的场景。订阅包含节点凭据，HTTP 传输可被链路上的第三方读取。服务器已有受信任的证书时，可以直接启用 HTTPS：

```bash
python3 deploy.py root@vpn.example.com \
  --subscription-host sub.example.com \
  --tls-cert /etc/letsencrypt/live/sub.example.com/fullchain.pem \
  --tls-key /etc/letsencrypt/live/sub.example.com/privkey.pem
```

证书应匹配订阅域名或 IP。证书续期后重启 `clash-vps-subscription.service` 来加载新证书。证书签发和续期由现有证书工具管理。

程序只有在从部署电脑验证订阅、确认无令牌路径返回 HTTP 404，并通过下载到的配置完成 HTTPS 代理请求后，才输出订阅地址和公网出口。把地址粘贴到 Clash Verge 的「订阅」页导入，选择 `VPS-REALITY`。

## 分流

[Clash 规则](rules/clash.yaml)使用 Mihomo 的 GeoSite 和 GeoIP 数据。内网、飞书、国内网站，以及 Apple 和 Microsoft 的中国区服务直连。境外 AI、YouTube、GitHub、Telegram 和其余流量走代理。已有 Clash Verge 将复用本机 GeoSite 和 Country 数据，首次验证时 Mihomo 可从其默认来源下载缺少的数据。

规则数据参考 [MetaCubeX/meta-rules-dat](https://github.com/MetaCubeX/meta-rules-dat)，国内域名分类参考其上游 [ChinaMax](https://github.com/blackmatrix7/ios_rule_script/tree/master/rule/Clash/ChinaMax)。sing-box 使用 [SagerNet 软件包源](https://sing-box.sagernet.org/installation/package-manager/)。

## 服务器验收与重试

用于验收的两个服务名如下：

```bash
systemctl is-active clash-vps-node clash-vps-subscription
systemctl is-enabled clash-vps-node clash-vps-subscription
ss -ltnp '( sport = :443 or sport = :9090 )'
```

启动失败时可以查看：

```bash
journalctl -u clash-vps-node -u clash-vps-subscription -n 40 --no-pager
```

服务配置和部署身份保存在目标 VPS 的 `/etc/clash-vps-bootstrap/`，由 root 管理。对同一主机重复执行会复用节点密钥和订阅令牌。公网验收失败时，先排查 DNS、云防火墙、系统防火墙或外网连通性，再用原命令重试。

目标地址、登录信息、节点密钥、令牌和生成的订阅都属于运行时信息。请通过私下的部署会话交付。
