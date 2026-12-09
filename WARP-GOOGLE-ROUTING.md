# Xray Cloudflare WARP 纯 IPv4 Google / Gemini / Antigravity 分流脚本

`setup-warp-google-routing.py` 是独立于 `install.py` 的后置增强脚本，用于解决 **VPS 原生 IP 被 Google AI（Gemini / Antigravity）判定地区不支持（`45631641: false`）** 的问题。

---

## 为什么需要这个脚本

1. **不影响 VPS 系统路由与 SSH**：将 Cloudflare WARP 运行在 `mode proxy`（仅监听 `127.0.0.1:40000`），不会接管整机网络。
2. **仅对 Google 系域名分流**：普通流量依然走 VPS 原生 `direct` 直出；Google / Gemini / Antigravity 相关域名（含入站 TLS SNI `sniffing`）走 `warp` 出口。
3. **强制纯 IPv4 出口，避开 WARP IPv6 送中坑**：
   - Cloudflare WARP 默认双栈，如果 Xray 直接把域名交给 WARP，WARP 经常优先走 `2a09:bac5:...` IPv6 出口，容易被 Google AI 判为不支持地区。
   - 本脚本在 Xray 中配置 `dns.queryStrategy = "UseIPv4"` 以及 `warp` 出站 `targetStrategy = "UseIPv4"`，确保 Google 流量始终走 WARP 的 IPv4 出口。
4. **安全兼容已有配置**：
   - 自动保留原有 `inbounds` 的 `listen` 与 `port`（兼容 `nginx` 443 SNI 复用场景，如 `127.0.0.1:10443`）；
   - 自动保留原配置文件属主与权限（如 `root:xray 0640`），修改前生成 `0600` 备份；
   - 先用 `xray run -test` 校验通过后再原子替换并重启服务。

---

## 系统要求

- 已安装 Xray-core（存在 `/usr/local/etc/xray/config.json` 与 `/usr/local/bin/xray`）
- 自动安装 WARP 支持 Ubuntu / Debian（基于 `/etc/os-release` 的 `VERSION_CODENAME`）
- Python 3.8+（仅使用标准库，无第三方依赖）

---

## 常用用法

### 1. 一键安装 WARP 并开启 Google 纯 IPv4 分流（保留原 VLESS 链接不变）

```bash
curl -fL https://raw.githubusercontent.com/change93n98/xray-vless-reality-installer/feat/warp-google-routing/setup-warp-google-routing.py -o setup-warp-google-routing.py
sudo python3 setup-warp-google-routing.py
```

### 2. 开启 WARP 分流的同时刷新一套全新的 VLESS + Reality 凭据

```bash
sudo python3 setup-warp-google-routing.py --rotate-vless --tag-name Xray-WARP
```

> 如果你的 Xray 躲在 `nginx` 443 SNI 复用后面（例如本地监听 `127.0.0.1:10443`），脚本会保留 `127.0.0.1:10443`，并默认按 `--external-port 443` 生成对外导入链接。

### 3. 顺便把 OpenAI / Claude 等域名也加入 WARP 分流

```bash
sudo python3 setup-warp-google-routing.py --extra-domains "geosite:openai,domain:claude.ai"
```

### 4. 日常巡检与刷新 WARP 出口

只读检查当前 WARP IPv4 出口与 Gemini `45631641` 状态：

```bash
python3 setup-warp-google-routing.py --check-only
```

当 WARP 出口 IP 偶发失效（`45631641: false`）时，仅重新注册并刷新 WARP（不动 Xray 配置与本地导入链接）：

```bash
sudo python3 setup-warp-google-routing.py --refresh-warp
```

### 5. 演练模式（仅校验配置，不写文件不重启）

```bash
python3 setup-warp-google-routing.py --dry-run --config /usr/local/etc/xray/config.json
```

---

## 参数一览

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--config` | `/usr/local/etc/xray/config.json` | Xray 配置文件路径 |
| `--warp-port` | `40000` | `warp-cli` 本地 SOCKS5 代理端口 |
| `--skip-warp-install` | 否 | 跳过 WARP 安装，仅更新 Xray 分流配置 |
| `--extra-domains` | 空 | 额外走 WARP 的域名/geosite（逗号分隔） |
| `--rotate-vless` | 否 | 同时刷新 UUID / Reality X25519 密钥 / Short ID 并打印导入链接 |
| `--sni` | 保留原值 | 配合 `--rotate-vless` 指定新的 Reality SNI |
| `--external-port` | `443` | 刷新链接时对外暴露的端口号 |
| `--tag-name` | `Xray-WARP` | 生成 `vless://` 链接末尾的备注名 |
| `--check-only` | 否 | 仅检查 WARP 状态、IPv4 与 Gemini `45631641` 标记 |
| `--refresh-warp` | 否 | 仅重新注册/重连 WARP 刷新出口 IP |
| `--dry-run` | 否 | 仅演练生成并校验 Xray 配置，不修改线上文件 |
