#!/usr/bin/env python3
"""
Standalone helper to configure Cloudflare WARP (local SOCKS5 proxy mode)
and IPv4-only Google/Gemini/Antigravity split routing for an existing Xray-core server.

Key properties:
- Does NOT modify VPS system routes (uses warp-cli proxy mode on 127.0.0.1:<port>).
- Preserves existing Xray inbound listen/port (safe for nginx 443 SNI multiplexing).
- Preserves file ownership/permissions (e.g. root:xray 0640) and creates 0600 backup.
- Forces IPv4-only resolution on the WARP outbound (targetStrategy: UseIPv4) to avoid
  Cloudflare WARP IPv6 ranges that Google AI frequently rejects.
- Validates generated config with `xray run -test` before atomic replacement.
- Supports --check-only, --dry-run, --refresh-warp, --rotate-vless, and --extra-domains.
"""

import argparse
import copy
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple


DEFAULT_GOOGLE_DOMAINS = [
    "geosite:google",
    "domain:google",
    "domain:google.com",
    "domain:googleapis.com",
    "domain:gstatic.com",
    "domain:googleusercontent.com",
    "domain:withgoogle.com",
    "domain:google.dev",
    "domain:ai.dev",
    "domain:deepmind.com",
    "domain:gvt1.com",
    "domain:gvt2.com",
]

XRAY_BIN_CANDIDATES = ["/usr/local/bin/xray", "/usr/bin/xray"]


def run_cmd(
    cmd: List[str],
    check: bool = True,
    capture: bool = True,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[int] = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        text=True,
        capture_output=capture,
        check=check,
        env=env,
        timeout=timeout,
    )


def find_xray_bin(explicit: Optional[str] = None) -> str:
    if explicit:
        if os.path.isfile(explicit) and os.access(explicit, os.X_OK):
            return explicit
        raise FileNotFoundError(f"Xray binary not executable: {explicit}")
    for path in XRAY_BIN_CANDIDATES:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    found = shutil.which("xray")
    if found:
        return found
    raise FileNotFoundError("Could not find xray binary in /usr/local/bin/xray or PATH")


def detect_os_codename() -> Tuple[str, str]:
    os_id = ""
    codename = ""
    os_release = Path("/etc/os-release")
    if os_release.exists():
        for line in os_release.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("ID="):
                os_id = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("VERSION_CODENAME="):
                codename = line.split("=", 1)[1].strip().strip('"')
    return os_id, codename


def install_and_configure_warp(warp_port: int) -> None:
    os_id, codename = detect_os_codename()
    if os_id not in ("ubuntu", "debian"):
        raise RuntimeError(
            f"Automatic WARP apt install supports Ubuntu/Debian only (detected ID={os_id!r}). "
            "Install cloudflare-warp manually and re-run with --skip-warp-install."
        )
    if not codename:
        raise RuntimeError("Could not determine VERSION_CODENAME from /etc/os-release")

    if not shutil.which("warp-cli"):
        print(f"[1/4] Installing cloudflare-warp for {os_id} ({codename})...")
        keyring = Path("/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg")
        gpg_key = run_cmd(
            ["curl", "-fsSL", "https://pkg.cloudflareclient.com/pubkey.gpg"],
            timeout=30,
        ).stdout
        subprocess.run(
            ["gpg", "--yes", "--dearmor", "--output", str(keyring)],
            input=gpg_key,
            text=True,
            check=True,
        )
        repo_line = (
            f"deb [signed-by={keyring}] https://pkg.cloudflareclient.com/ {codename} main\n"
        )
        Path("/etc/apt/sources.list.d/cloudflare-client.list").write_text(
            repo_line, encoding="utf-8"
        )
        env = os.environ.copy()
        env["DEBIAN_FRONTEND"] = "noninteractive"
        run_cmd(["apt-get", "update", "-qq"], env=env, timeout=120)
        run_cmd(["apt-get", "install", "-y", "-qq", "cloudflare-warp"], env=env, timeout=300)
    else:
        print("[1/4] cloudflare-warp is already installed.")

    run_cmd(["systemctl", "enable", "--now", "warp-svc"], timeout=30)
    time.sleep(2)

    reg_check = run_cmd(
        ["warp-cli", "--accept-tos", "registration", "show"], check=False, timeout=15
    )
    if reg_check.returncode != 0:
        print("Registering new Cloudflare WARP client...")
        run_cmd(["warp-cli", "--accept-tos", "registration", "new"], timeout=30)

    configure_warp_proxy(warp_port)


def configure_warp_proxy(warp_port: int) -> None:
    print(f"Configuring WARP proxy mode on 127.0.0.1:{warp_port}...")
    run_cmd(["warp-cli", "--accept-tos", "mode", "proxy"], timeout=15)
    run_cmd(["warp-cli", "--accept-tos", "proxy", "port", str(warp_port)], timeout=15)
    run_cmd(["warp-cli", "--accept-tos", "connect"], timeout=20)

    for attempt in range(1, 9):
        st = run_cmd(["warp-cli", "--accept-tos", "status"], check=False, timeout=15)
        out = (st.stdout or st.stderr).strip()
        if "connected" in out.lower() and "disconnect" not in out.lower():
            print(f"WARP connected (attempt {attempt}).")
            return
        time.sleep(2)
    raise RuntimeError("WARP did not reach Connected state in time; check `warp-cli status`.")


def refresh_warp(warp_port: int) -> None:
    if not shutil.which("warp-cli"):
        raise FileNotFoundError("warp-cli is not installed")
    print("Refreshing Cloudflare WARP registration & proxy connection...")
    run_cmd(["warp-cli", "--accept-tos", "disconnect"], check=False, timeout=15)
    run_cmd(["warp-cli", "--accept-tos", "registration", "delete"], check=False, timeout=15)
    time.sleep(1)
    run_cmd(["warp-cli", "--accept-tos", "registration", "new"], timeout=30)
    configure_warp_proxy(warp_port)


def resolve_ipv4(hostname: str) -> str:
    infos = socket.getaddrinfo(hostname, 443, socket.AF_INET, socket.SOCK_STREAM)
    if not infos:
        raise RuntimeError(f"Failed to resolve IPv4 address for {hostname}")
    return infos[0][4][0]


def check_warp_status(warp_port: int) -> Dict[str, Optional[str]]:
    result: Dict[str, Optional[str]] = {
        "warp_status": None,
        "ipv4": None,
        "country": None,
        "org": None,
        "gemini_45631641": None,
    }
    if shutil.which("warp-cli"):
        st = run_cmd(["warp-cli", "--accept-tos", "status"], check=False, timeout=10)
        result["warp_status"] = (st.stdout or st.stderr).strip().splitlines()[0] if (st.stdout or st.stderr).strip() else "unknown"

    ipinfo_proc = run_cmd(
        [
            "curl",
            "--socks5",
            f"127.0.0.1:{warp_port}",
            "-4",
            "-sS",
            "--max-time",
            "8",
            "https://ipinfo.io/json",
        ],
        check=False,
        timeout=12,
    )
    if ipinfo_proc.returncode == 0 and ipinfo_proc.stdout.strip():
        try:
            info = json.loads(ipinfo_proc.stdout)
            result["ipv4"] = info.get("ip")
            result["country"] = info.get("country")
            result["org"] = info.get("org")
        except json.JSONDecodeError:
            pass

    try:
        gem_ip4 = resolve_ipv4("gemini.google.com")
        gem_proc = run_cmd(
            [
                "curl",
                "--socks5",
                f"127.0.0.1:{warp_port}",
                "-4",
                "--resolve",
                f"gemini.google.com:443:{gem_ip4}",
                "-sS",
                "--max-time",
                "10",
                "-A",
                "Mozilla/5.0",
                "https://gemini.google.com/",
            ],
            check=False,
            timeout=15,
        )
        m = re.search(r'45631641\\?":(true|false)', gem_proc.stdout or "")
        result["gemini_45631641"] = m.group(1) if m else "unknown"
    except Exception as exc:
        result["gemini_45631641"] = f"error: {exc}"

    return result


def parse_x25519_output(output: str) -> Tuple[str, str]:
    m_priv = re.search(r"PrivateKey:\s*(\S+)", output) or re.search(
        r"Private key:\s*(\S+)", output
    )
    m_pub = re.search(r"Password \(PublicKey\):\s*(\S+)", output) or re.search(
        r"Public key:\s*(\S+)", output
    )
    if not m_priv or not m_pub:
        raise RuntimeError("Could not parse private/public key from `xray x25519` output")
    return m_priv.group(1), m_pub.group(1)


def generate_vless_credentials(xray_bin: str) -> Tuple[str, str, str, str]:
    uuid = run_cmd([xray_bin, "uuid"], timeout=10).stdout.strip()
    x25519_out = run_cmd([xray_bin, "x25519"], timeout=10).stdout
    priv_key, pub_key = parse_x25519_output(x25519_out)
    short_id = secrets.token_hex(4)
    return uuid, priv_key, pub_key, short_id


def build_updated_xray_config(
    raw_config: dict,
    warp_port: int,
    domains: List[str],
    rotate_creds: Optional[Tuple[str, str, str, str]] = None,
    override_sni: Optional[str] = None,
) -> Tuple[dict, Optional[Dict[str, str]]]:
    """
    Pure transform of Xray config dict.
    Returns (updated_config, rotated_public_info_or_None).
    """
    cfg = copy.deepcopy(raw_config)

    # 1. DNS: force IPv4 query strategy so Xray resolves A records for WARP outbound
    dns_cfg = cfg.get("dns")
    if not isinstance(dns_cfg, dict):
        dns_cfg = {}
    if not dns_cfg.get("servers"):
        dns_cfg["servers"] = ["1.1.1.1", "8.8.8.8"]
    dns_cfg["queryStrategy"] = "UseIPv4"
    cfg["dns"] = dns_cfg

    # 2. Inbounds: enable sniffing; optionally rotate VLESS+Reality credentials
    inbounds = cfg.get("inbounds")
    if not isinstance(inbounds, list) or not inbounds:
        raise ValueError("Xray config has no inbounds")

    rotated_meta: Optional[Dict[str, str]] = None
    for idx, inbound in enumerate(inbounds):
        if not isinstance(inbound, dict):
            continue
        sniff = inbound.get("sniffing")
        if not isinstance(sniff, dict):
            sniff = {}
        sniff["enabled"] = True
        dest_override = list(sniff.get("destOverride") or [])
        for proto in ("http", "tls", "quic"):
            if proto not in dest_override:
                dest_override.append(proto)
        sniff["destOverride"] = dest_override
        inbound["sniffing"] = sniff

        if (
            rotate_creds is not None
            and rotated_meta is None
            and inbound.get("protocol") == "vless"
        ):
            uuid, priv_key, pub_key, short_id = rotate_creds
            settings = inbound.setdefault("settings", {})
            clients = settings.get("clients")
            if isinstance(clients, list) and clients and isinstance(clients[0], dict):
                clients[0]["id"] = uuid
                clients[0].setdefault("flow", "xtls-rprx-vision")
            else:
                settings["clients"] = [{"id": uuid, "flow": "xtls-rprx-vision"}]
            settings.setdefault("decryption", "none")

            stream = inbound.setdefault("streamSettings", {})
            reality = stream.get("realitySettings")
            if not isinstance(reality, dict):
                raise ValueError(
                    f"Inbound #{idx} is vless but has no realitySettings; cannot rotate Reality keys"
                )
            existing_snis = reality.get("serverNames") or []
            sni = override_sni or (existing_snis[0] if existing_snis else "www.tesla.com")
            reality["dest"] = f"{sni}:443"
            reality["serverNames"] = [sni]
            reality["privateKey"] = priv_key
            reality["shortIds"] = [short_id]

            rotated_meta = {
                "uuid": uuid,
                "pbk": pub_key,
                "sid": short_id,
                "sni": sni,
                "flow": settings["clients"][0].get("flow", "xtls-rprx-vision"),
                "port": str(inbound.get("port", 443)),
                "listen": str(inbound.get("listen", "")),
            }

    if rotate_creds is not None and rotated_meta is None:
        raise ValueError("--rotate-vless requested, but no vless inbound found in config")

    # 3. Outbounds: ensure default direct outbound stays first, upsert IPv4-only warp outbound
    outbounds = cfg.get("outbounds")
    if not isinstance(outbounds, list) or not outbounds:
        outbounds = [{"protocol": "freedom", "tag": "direct"}]

    warp_outbound = {
        "protocol": "socks",
        "tag": "warp",
        "targetStrategy": "UseIPv4",
        "settings": {
            "servers": [
                {
                    "address": "127.0.0.1",
                    "port": warp_port,
                }
            ]
        },
    }
    replaced_warp = False
    for i, ob in enumerate(outbounds):
        if isinstance(ob, dict) and ob.get("tag") == "warp":
            outbounds[i] = warp_outbound
            replaced_warp = True
            break
    if not replaced_warp:
        outbounds.append(warp_outbound)
    cfg["outbounds"] = outbounds

    # 4. Routing: idempotently upsert the warp rule for target domains
    routing = cfg.get("routing")
    if not isinstance(routing, dict):
        routing = {}
    routing.setdefault("domainStrategy", "AsIs")
    rules = routing.get("rules")
    if not isinstance(rules, list):
        rules = []

    dedup_domains: List[str] = []
    for d in domains:
        d = d.strip()
        if d and d not in dedup_domains:
            dedup_domains.append(d)

    warp_rule = {
        "type": "field",
        "domain": dedup_domains,
        "outboundTag": "warp",
    }

    updated_rule = False
    for i, rule in enumerate(rules):
        if isinstance(rule, dict) and rule.get("outboundTag") == "warp" and "domain" in rule:
            rules[i] = warp_rule
            updated_rule = True
            break
    if not updated_rule:
        rules.insert(0, warp_rule)

    routing["rules"] = rules
    cfg["routing"] = routing

    return cfg, rotated_meta


def fetch_public_ip(version: str) -> Optional[str]:
    proc = run_cmd(
        ["curl", f"-s{version}", "--max-time", "6", "https://ifconfig.me"],
        check=False,
        timeout=10,
    )
    ip = (proc.stdout or "").strip()
    if proc.returncode != 0 or not ip:
        return None
    return f"[{ip}]" if ":" in ip else ip


def format_vless_link(meta: Dict[str, str], ip: str, external_port: int, tag_name: str) -> str:
    return (
        f"vless://{meta['uuid']}@{ip}:{external_port}"
        f"?encryption=none&flow={meta['flow']}"
        f"&security=reality&sni={meta['sni']}"
        f"&fp=chrome&pbk={meta['pbk']}&sid={meta['sid']}"
        f"&type=tcp&headerType=none#{tag_name}"
    )


def validate_and_apply_config(
    config_path: Path,
    new_cfg: dict,
    xray_bin: str,
    dry_run: bool,
) -> Optional[Path]:
    stat_info = config_path.stat()

    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="xray-warp-test-",
        suffix=".json",
        dir=str(config_path.parent) if not dry_run else None,
        delete=False,
    ) as tf:
        json.dump(new_cfg, tf, indent=2)
        tf.write("\n")
        tmp_path = Path(tf.name)

    try:
        os.chmod(tmp_path, stat_info.st_mode & 0o777)
        test_res = run_cmd([xray_bin, "run", "-test", "-config", str(tmp_path)], check=False, timeout=20)
        if test_res.returncode != 0:
            raise RuntimeError(
                f"Xray config validation failed:\n{test_res.stdout}\n{test_res.stderr}"
            )
        print("Xray config validation passed (`Configuration OK.`).")

        if dry_run:
            print("[dry-run] Skipping backup, config overwrite, and service restart.")
            return None

        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = config_path.with_name(f"{config_path.name}.bak-{ts}")
        shutil.copy2(config_path, backup_path)
        os.chmod(backup_path, 0o600)
        print(f"Backed up previous config to {backup_path} (mode 0600).")

        os.chown(tmp_path, stat_info.st_uid, stat_info.st_gid)
        os.chmod(tmp_path, stat_info.st_mode & 0o777)
        os.replace(tmp_path, config_path)
        tmp_path = None  # type: ignore[assignment]
        return backup_path
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Configure Cloudflare WARP proxy + IPv4-only Google/Gemini/Antigravity routing for Xray."
    )
    parser.add_argument(
        "--config",
        default="/usr/local/etc/xray/config.json",
        help="Path to Xray config.json (default: /usr/local/etc/xray/config.json)",
    )
    parser.add_argument(
        "--xray-bin",
        default=None,
        help="Explicit path to xray binary (default: auto-detect /usr/local/bin/xray)",
    )
    parser.add_argument(
        "--warp-port",
        type=int,
        default=40000,
        help="Local SOCKS5 port for warp-cli proxy mode (default: 40000)",
    )
    parser.add_argument(
        "--skip-warp-install",
        action="store_true",
        help="Skip installing/configuring warp-cli; only update Xray routing config",
    )
    parser.add_argument(
        "--extra-domains",
        default="",
        help="Comma-separated extra Xray domain rules to route via WARP (e.g. geosite:openai,domain:claude.ai)",
    )
    parser.add_argument(
        "--rotate-vless",
        action="store_true",
        help="Also rotate VLESS UUID, Reality X25519 keys, and Short ID, then print new vless:// link",
    )
    parser.add_argument(
        "--sni",
        default=None,
        help="Override Reality SNI when --rotate-vless is used (default: keep existing SNI)",
    )
    parser.add_argument(
        "--external-port",
        type=int,
        default=443,
        help="External port to print in rotated vless:// URI (default: 443, useful behind nginx SNI mux)",
    )
    parser.add_argument(
        "--tag-name",
        default="Xray-WARP",
        help="Fragment tag name for printed vless:// URI (default: Xray-WARP)",
    )
    parser.add_argument(
        "--refresh-warp",
        action="store_true",
        help="Only re-register/reconnect WARP proxy and re-check Gemini IPv4 status (do not touch Xray config)",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Read-only check of WARP proxy status, IPv4 egress, and Gemini 45631641 flag",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate proposed Xray config changes without overwriting config.json or restarting Xray",
    )
    return parser.parse_args(argv)


def print_check_report(report: Dict[str, Optional[str]], warp_port: int) -> None:
    print("\n" + "=" * 48)
    print(f"WARP PROXY CHECK (127.0.0.1:{warp_port})")
    print("=" * 48)
    print(f"WARP Status     : {report['warp_status']}")
    print(f"WARP IPv4       : {report['ipv4']} ({report['country']}, {report['org']})")
    print(f"Gemini 45631641 : {report['gemini_45631641']}")
    if report["gemini_45631641"] == "true":
        print("Result          : OK (Google AI / Gemini IPv4 unlocked)")
    else:
        print("Result          : NOT unlocked yet (try --refresh-warp to request a new WARP egress)")
    print("=" * 48 + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    if args.check_only:
        report = check_warp_status(args.warp_port)
        print_check_report(report, args.warp_port)
        return 0 if report["gemini_45631641"] == "true" else 1

    if os.geteuid() != 0 and not args.dry_run:
        print("Error: please run as root (e.g. sudo python3 setup-warp-google-routing.py).", file=sys.stderr)
        return 1

    if args.refresh_warp:
        refresh_warp(args.warp_port)
        report = check_warp_status(args.warp_port)
        print_check_report(report, args.warp_port)
        return 0 if report["gemini_45631641"] == "true" else 1

    config_path = Path(args.config)
    if not config_path.is_file():
        print(f"Error: Xray config not found at {config_path}", file=sys.stderr)
        return 1

    xray_bin = find_xray_bin(args.xray_bin)

    if not args.skip_warp_install and not args.dry_run:
        install_and_configure_warp(args.warp_port)
        print("[2/4] Verifying WARP IPv4 egress and Gemini availability...")
        report = check_warp_status(args.warp_port)
        print_check_report(report, args.warp_port)
    else:
        print("[1-2/4] Skipping WARP installation (--skip-warp-install or --dry-run).")

    print(f"[3/4] Updating Xray config ({config_path}) with IPv4-only WARP routing...")
    raw_cfg = json.loads(config_path.read_text(encoding="utf-8"))

    domains = list(DEFAULT_GOOGLE_DOMAINS)
    if args.extra_domains:
        domains.extend([d.strip() for d in args.extra_domains.split(",") if d.strip()])

    rotate_creds = generate_vless_credentials(xray_bin) if args.rotate_vless else None
    new_cfg, rotated_meta = build_updated_xray_config(
        raw_cfg,
        warp_port=args.warp_port,
        domains=domains,
        rotate_creds=rotate_creds,
        override_sni=args.sni,
    )

    validate_and_apply_config(config_path, new_cfg, xray_bin, dry_run=args.dry_run)

    if not args.dry_run:
        print("[4/4] Restarting xray service...")
        run_cmd(["systemctl", "restart", "xray"], timeout=20)
        time.sleep(1)
        active = run_cmd(["systemctl", "is-active", "xray"], check=False, timeout=10).stdout.strip()
        print(f"xray.service status: {active}")
        if active != "active":
            print("Error: xray.service is not active after restart.", file=sys.stderr)
            return 1

    if rotated_meta is not None:
        ipv4 = fetch_public_ip("4")
        ipv6 = fetch_public_ip("6")
        print("\n" + "=" * 48)
        print("VLESS CREDENTIALS ROTATED")
        print("=" * 48)
        print(f"Reality SNI : {rotated_meta['sni']}")
        print(f"UUID        : {rotated_meta['uuid']}")
        print(f"Public Key  : {rotated_meta['pbk']}")
        print(f"Short ID    : {rotated_meta['sid']}")
        print("-" * 48)
        if ipv4:
            print("VLESS LINK (IPv4):")
            print(format_vless_link(rotated_meta, ipv4, args.external_port, args.tag_name))
        if ipv6:
            print("VLESS LINK (IPv6):")
            print(format_vless_link(rotated_meta, ipv6, args.external_port, args.tag_name))
        if not ipv4 and not ipv6:
            print("Could not auto-detect public IP; replace <YOUR_IP> manually.")
        print("=" * 48 + "\n")
    else:
        print("Done. Existing VLESS UUID/Reality keys were preserved (no client re-import needed).")

    return 0


if __name__ == "__main__":
    sys.exit(main())
