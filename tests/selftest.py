#!/usr/bin/env python3
"""端到端自测：启动与 Docker Compose 相同的 gunicorn 命令，
跑通“生成/使用样片 → 上传 → 来回选帧 → 预览 → 下载 → 坏文件拒收 → 继续下一份”，
并测量服务 worker 进程峰值 RSS（预算 160 MiB）。

用法：
    .venv/bin/python tests/selftest.py            # 使用 samples/ 下已有样片
    .venv/bin/python tests/selftest.py --regen    # 先调用生成脚本重建样片
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
RESULT_JSON = ROOT / "selftest_result.json"
RSS_BUDGET_MIB = 160

CHECKS: list[dict] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def ensure_samples(regen: bool) -> dict:
    gen = [sys.executable, str(ROOT / "scripts" / "generate_samples.py"),
           "--output", str(SAMPLES)]
    need = regen or not (SAMPLES / "manifest.json").is_file()
    if need:
        print("== 生成样片 ==")
        r = subprocess.run(gen, cwd=str(ROOT), capture_output=True, text=True, timeout=420)
        if r.returncode != 0:
            print(r.stdout[-2000:])
            print(r.stderr[-4000:])
            raise SystemExit("样片生成失败")
        print(r.stdout.strip().splitlines()[-1])
    return json.loads((SAMPLES / "manifest.json").read_text(encoding="utf-8"))


def proc_status_field(pid: int, field: str) -> int | None:
    try:
        for line in (Path("/proc") / str(pid) / "status").read_text().splitlines():
            if line.startswith(field + ":"):
                return int(line.split()[1])  # kB
    except OSError:
        return None
    return None


def child_pids(ppid: int) -> list[int]:
    out = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            stat = (p / "stat").read_text()
            rest = stat[stat.rfind(")") + 2:].split()
            if int(rest[1]) == ppid:  # rest[0]=state, rest[1]=ppid
                out.append(int(p.name))
        except (OSError, IndexError, ValueError):
            continue
    return out


def png_raw_sha(content: bytes) -> tuple[str, tuple[int, int], str]:
    im = Image.open(io.BytesIO(content))
    im.load()
    rgba = im.convert("RGBA")
    return hashlib.sha256(rgba.tobytes()).hexdigest(), rgba.size, im.mode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--regen", action="store_true")
    args = ap.parse_args()

    manifest = ensure_samples(args.regen)
    data_dir = ROOT / ".selftest-data"
    if data_dir.exists():
        import shutil
        shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True)
    server_log = data_dir / "server.log"

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["APNG_DATA_DIR"] = str(data_dir)
    env["MALLOC_ARENA_MAX"] = "2"
    env["PYTHONUNBUFFERED"] = "1"

    print(f"== 启动 gunicorn（与 Docker CMD 一致）端口 {port} ==")
    log_fh = server_log.open("wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "gunicorn", "-k", "gthread", "-w", "1",
         "--threads", "4", "-b", f"127.0.0.1:{port}", "--timeout", "600",
         "app.server:app"],
        cwd=str(ROOT), env=env, stdout=log_fh, stderr=subprocess.STDOUT,
    )

    session = requests.Session()
    t_start = time.time()
    try:
        # 等待健康检查
        healthy = False
        last_err = None
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                r = session.get(base + "/healthz", timeout=3)
                if r.status_code == 200 and r.json().get("ok"):
                    healthy = True
                    break
            except requests.RequestException as e:
                last_err = e
            time.sleep(1)
        check("服务启动并通过 /healthz", healthy,
              f"pid={proc.pid} 用时 {time.time()-t_start:.1f}s err={last_err}")
        if not healthy:
            print(server_log.read_text(errors="replace")[-4000:])
            return finish(1)

        # 页面与静态资源
        r = session.get(base + "/", timeout=10)
        check("首页 HTML 可访问且含标题", r.status_code == 200 and "APNG 选帧台" in r.text,
              f"status={r.status_code}")
        r = session.get(base + "/static/app.js", timeout=10)
        check("静态 JS 可访问", r.status_code == 200 and "upload" in r.text,
              f"status={r.status_code}")
        r = session.post(base + "/upload", timeout=10)  # 别名路由：无文件应返回 400
        check("兼容上传别名 /upload 已接线（无文件→400 NO_FILE）",
              r.status_code == 400 and r.json().get("error", {}).get("code") == "NO_FILE",
              f"status={r.status_code}")
        r = session.get(base + "/api/runtime", timeout=10)
        rt = r.json().get("runtime", {}) if r.ok else {}
        check("/api/runtime 可用", r.ok and "rss_peak_mib" in rt, json.dumps(rt, ensure_ascii=False))

        # ------------------------------------------------------------ 主样片上传
        good = SAMPLES / "good_intro.apng"
        t0 = time.time()
        with good.open("rb") as fh:
            r = session.post(base + "/api/upload",
                              files={"file": (good.name, fh, "application/octet-stream")},
                              timeout=(10, 600))
        up_dt = time.time() - t0
        up = r.json() if r.content else {}
        check("主样片上传返回 200", r.status_code == 200 and up.get("ok") is True,
              f"status={r.status_code} 处理耗时 {up_dt:.1f}s")
        job = (up.get("job") or {})
        jid = job.get("job_id", "")
        check("任务 ID 为 12 位 hex", bool(__import__("re").fullmatch(r"[0-9a-f]{12}", jid)), jid)
        cv = job.get("canvas", {})
        check("画布为 2048×2048 / 8bit / RGBA / 非隔行",
              cv.get("width") == 2048 and cv.get("height") == 2048
              and cv.get("bit_depth") == 8 and cv.get("color_type") == 6
              and cv.get("interlace") == 0, json.dumps(cv, ensure_ascii=False))
        check("封面+120 动画：all_frames=121", len(job.get("all_frames", [])) == 121,
              f"actual={len(job.get('all_frames', []))}")
        check("动画帧号列表 = 120 且封面不计入",
              job.get("animation_frame_count") == 120
              and job.get("cover_excluded_from_numbering") is True
              and len(job.get("picker_frames", [])) == 120,
              f"count={job.get('animation_frame_count')} excluded={job.get('cover_excluded_from_numbering')}")
        nums = [f["frame_no"] for f in job.get("picker_frames", [])]
        idxs = [f["index"] for f in job.get("picker_frames", [])]
        check("动画帧号 1..120 连续，映射 APNG 索引 1..120",
              nums == list(range(1, 121)) and idxs == list(range(1, 121)),
              f"nums_head={nums[:3]} nums_tail={nums[-3:]}")
        check("封面条目为索引 0 且有 URL",
              job.get("cover", {}).get("index") == 0 and job["cover"].get("urls", {}).get("full"))

        exp_head = manifest["headline"]
        # ------------------------------------------------- 120 帧逐帧像素比对
        mismatches = []
        t0 = time.time()
        for fe in exp_head["frames"]:
            i = fe["apng_index"]
            rr = session.get(base + f"/api/jobs/{jid}/frame/{i}.png", timeout=60)
            if rr.status_code != 200 or rr.headers.get("Content-Type") != "image/png":
                mismatches.append((fe["frame_no"], f"http {rr.status_code}"))
                continue
            sha, size, mode = png_raw_sha(rr.content)
            if size != (2048, 2048) or mode != "RGBA" or sha != fe["sha256_raw_rgba"]:
                mismatches.append((fe["frame_no"], f"size={size} mode={mode} sha={sha[:12]}"))
        check("120 个动画帧下载后像素与独立参考合成逐帧一致（含混合/处置还原）",
              not mismatches, f"不一致 {len(mismatches)} 个，耗时 {time.time()-t0:.1f}s；前例={mismatches[:3]}")

        # 封面像素比对
        rr = session.get(base + f"/api/jobs/{jid}/cover.png", timeout=60)
        sha, size, mode = png_raw_sha(rr.content) if rr.ok else ("", None, None)
        check("独立封面下载像素与参考一致（2048² RGBA）",
              rr.status_code == 200 and size == (2048, 2048) and mode == "RGBA"
              and sha == exp_head["cover"]["sha256_raw_rgba"], f"status={rr.status_code}")

        # ------------------------------------------------- 来回选帧（picker 端点）
        walk = [1, 120, 2, 119, 30, 90, 60, 48, 1, 120, 42, 7, 119]
        walk_bad = []
        for no in walk:
            fe = next(f for f in exp_head["frames"] if f["frame_no"] == no)
            rr = session.get(base + f"/api/jobs/{jid}/picker/{no}.png", timeout=60)
            if rr.status_code != 200:
                walk_bad.append((no, f"http {rr.status_code}"))
                continue
            sha, size, _ = png_raw_sha(rr.content)
            if size != (2048, 2048) or sha != fe["sha256_raw_rgba"]:
                walk_bad.append((no, "pixel mismatch"))
        check("来回选帧序列 1→120→2→119… 全部正确", not walk_bad, f"bad={walk_bad}")

        # 下载附件头 + dl 参数
        rr = session.get(base + f"/api/jobs/{jid}/picker/42.png",
                         params={"dl": "1"}, timeout=60)
        cd = rr.headers.get("Content-Disposition", "")
        check("下载端点返回 attachment 与 .png 文件名",
              rr.status_code == 200 and "attachment" in cd and ".png" in cd
              and rr.content[:8] == b"\x89PNG\r\n\x1a\n", cd[:120])

        # 缩略图
        rr = session.get(base + f"/api/jobs/{jid}/thumb/0.png", timeout=30)
        _, size0, _ = png_raw_sha(rr.content) if rr.ok else ("", None, None)
        rr2 = session.get(base + f"/api/jobs/{jid}/thumb/120.png", timeout=30)
        _, size120, _ = png_raw_sha(rr2.content) if rr2.ok else ("", None, None)
        check("缩略图端点返回 ≤320px PNG",
              rr.ok and rr2.ok and max(size0) <= 320 and max(size120) <= 320,
              f"thumb0={size0} thumb120={size120}")

        # 清单 API / 列表 / 404
        r = session.get(base + f"/api/jobs/{jid}/manifest", timeout=30)
        check("manifest API 200 且帧数一致", r.ok and len(r.json()["job"]["all_frames"]) == 121)
        r = session.get(base + "/api/jobs", timeout=30)
        check("任务列表 API 包含当前任务", r.ok and any(j["job_id"] == jid for j in r.json()["jobs"]))
        r = session.get(base + f"/api/jobs/{jid}/frame/9999.png", timeout=30)
        check("越界帧索引返回 404 JSON", r.status_code == 404 and r.json()["ok"] is False)
        r = session.get(base + "/api/jobs/deadbeefdead/manifest", timeout=30)
        check("未知任务返回 404 JSON", r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND")

        # ------------------------------------------------- 坏样片拒收 + 服务延续
        bad_cases = [
            ("bad_signature.apng", "BAD_SIGNATURE", "签名"),
            ("bad_crc_fctl.apng", "CRC_MISMATCH", "CRC"),
            ("bad_crc_fdat.apng", "CRC_MISMATCH", "CRC"),
            ("bad_rect.apng", "RECT_OUT_OF_BOUNDS", "越界"),
            ("bad_truncated.apng", "TRUNCATED", "截断"),
            ("bad_truncated_frame.apng", "TRUNCATED", "截断"),
            ("bad_truncated_data.apng", "TRUNCATED", "截断"),
            ("bad_interlaced.apng", "UNSUPPORTED_FORMAT", "隔行"),
        ]
        for name, expect_code, kw in bad_cases:
            p = SAMPLES / name
            with p.open("rb") as fh:
                r = session.post(base + "/api/upload",
                                  files={"file": (name, fh, "application/octet-stream")},
                                  timeout=(10, 300))
            try:
                body = r.json()
            except Exception:
                body = {}
            err = body.get("error") or {}
            ok = r.status_code in (400, 422) and body.get("ok") is False \
                and err.get("code") == expect_code and kw in (err.get("message") or "")
            check(f"坏样片拒收 {name} → {expect_code}（含“{kw}”原因）", ok,
                  f"http={r.status_code} code={err.get('code')} msg={(err.get('message') or '')[:60]}")

        # 连续坏文件后，服务仍能处理下一份：再传一次主样片
        t0 = time.time()
        with good.open("rb") as fh:
            r = session.post(base + "/api/upload",
                              files={"file": ("good_intro.apng", fh, "application/octet-stream")},
                              timeout=(10, 600))
        up2 = r.json() if r.content else {}
        jid2 = (up2.get("job") or {}).get("job_id", "")
        check("全部坏样片之后再次上传主样片仍成功（服务可继续打开下一份）",
              r.status_code == 200 and up2.get("ok") and up2["job"]["animation_frame_count"] == 120,
              f"status={r.status_code} 耗时 {time.time()-t0:.1f}s jid={jid2}")

        # 普通静态 PNG 路径
        png_path = SAMPLES / "plain_cover.png"
        with png_path.open("rb") as fh:
            r = session.post(base + "/api/upload",
                              files={"file": ("plain_cover.png", fh, "image/png")},
                              timeout=(10, 300))
        pj = (r.json().get("job") if r.content else {}) or {}
        check("普通静态 PNG 上传成功并列为 1 帧",
              r.status_code == 200 and pj.get("animation_frame_count") == 1
              and len(pj.get("all_frames", [])) == 1, f"status={r.status_code}")
        jid_png = pj.get("job_id", "")
        if jid_png:
            rr = session.get(base + f"/api/jobs/{jid_png}/frame/0.png", timeout=60)
            sha, size, mode = png_raw_sha(rr.content) if rr.ok else ("", None, None)
            check("静态 PNG 下载像素与封面参考一致",
                  rr.ok and size == (2048, 2048) and sha == exp_head["cover"]["sha256_raw_rgba"],
                  f"size={size}")

        # 删除任务 API
        if jid2:
            r = session.delete(base + f"/api/jobs/{jid2}", timeout=30)
            check("DELETE 任务返回 ok", r.ok and r.json().get("deleted") == jid2)
            r = session.get(base + f"/api/jobs/{jid2}/manifest", timeout=30)
            check("删除后清单 404", r.status_code == 404)

        # ------------------------------------------------- RSS 测量
        time.sleep(1)
        worker_pids = child_pids(proc.pid)
        rss_samples = {}
        peak_mib = 0.0
        for pid in [proc.pid] + worker_pids:
            hwm_kb = proc_status_field(pid, "VmHWM")
            rss_kb = proc_status_field(pid, "VmRSS")
            role = "gunicorn-master" if pid == proc.pid else f"worker-{pid}"
            rss_samples[role] = {"vmhwm_mib": round((hwm_kb or 0) / 1024, 1),
                                 "vmrss_mib": round((rss_kb or 0) / 1024, 1)}
            peak_mib = max(peak_mib, (hwm_kb or 0) / 1024)
        r = session.get(base + "/api/runtime", timeout=10)
        api_rt = r.json().get("runtime", {}) if r.ok else {}
        check(f"服务进程峰值 RSS ≤ {RSS_BUDGET_MIB} MiB",
              peak_mib <= RSS_BUDGET_MIB,
              f"实测 worker VmHWM 最大值={peak_mib:.1f} MiB；/api/runtime={api_rt.get('rss_peak_mib')}；"
              f"明细={json.dumps(rss_samples, ensure_ascii=False)}")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_fh.close()

    passed = sum(1 for c in CHECKS if c["ok"])
    total = len(CHECKS)
    result = {
        "passed": passed, "total": total,
        "all_passed": passed == total,
        "rss": rss_samples if 'rss_samples' in dir() else {},
        "rss_peak_mib": round(peak_mib, 1) if 'peak_mib' in dir() else None,
        "budget_mib": RSS_BUDGET_MIB,
        "checks": CHECKS,
    }
    RESULT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n== 自测结果：{passed}/{total} 通过 ==")
    print(f"== 峰值 RSS：{result['rss_peak_mib']} MiB（预算 {RSS_BUDGET_MIB}） ==")
    print(f"== 详细结果写入 {RESULT_JSON} ==")
    return 0 if passed == total else 1


def finish(code: int) -> int:
    RESULT_JSON.write_text(json.dumps({"all_passed": False, "checks": CHECKS},
                                      ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"自测未完成：{sum(1 for c in CHECKS if c['ok'])}/{len(CHECKS)} 通过")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
