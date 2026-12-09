#!/usr/bin/env python3
"""4096×4096 三帧样片的端到端验收自测（与 Docker CMD 相同的 gunicorn 启动方式）。

覆盖任务要求：
1. 上传 4096² 三帧好片，按原编号 1..3 在选帧页端点来回预览、下载整幅 PNG；
2. 逐帧 RGBA 与独立参考合成（scripts/generate_4096_sample.py）逐像素核对；
3. 重点钉死：第一帧首行 Up 反滤波正确（首/末行颜色不同、不串色）；
   第二帧 DISPOSE_PREVIOUS 照常出图，第三帧在“还原后的底图”上局部 OVER；
4. 再传“末帧 fdAT 截断”副本：网页/API 报 TRUNCATED，坏片不留任务目录或暂存文件，
   已收的好片仍能取图；
5. 收片与下载期间服务 worker 峰值 RSS ≤ 160 MiB；记录好片出图耗时与额外暂存峰值。

用法：
    .venv/bin/python tests/selftest_4096.py
    .venv/bin/python tests/selftest_4096.py --regen   # 先重建 4096 样片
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
SAMPLES = ROOT / "samples_4k"
RESULT_JSON = ROOT / "selftest_4096_result.json"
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


def ensure_samples(regen: bool) -> None:
    need = regen or not (SAMPLES / "reference_manifest.json").is_file()
    if need:
        print("== 生成 4096 三帧样片 ==")
        r = subprocess.run(
            [sys.executable, "-I", str(ROOT / "scripts" / "generate_4096_sample.py"),
             "--output", str(SAMPLES)],
            capture_output=True, text=True, timeout=300,
        )
        if r.returncode != 0:
            print(r.stdout); print(r.stderr)
            raise SystemExit("4096 样片生成失败")
        print(r.stdout.strip().splitlines()[-1])


def child_pids(ppid: int) -> list[int]:
    out = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            stat = (p / "stat").read_text()
            rest = stat[stat.rfind(")") + 2:].split()
            if int(rest[1]) == ppid:
                out.append(int(p.name))
        except (OSError, IndexError, ValueError):
            continue
    return out


def status_field(pid: int, field: str) -> int | None:
    try:
        for line in (Path("/proc") / str(pid) / "status").read_text().splitlines():
            if line.startswith(field + ":"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


def png_rgba_sha(content: bytes) -> tuple[str, tuple[int, int]]:
    im = Image.open(io.BytesIO(content))
    rgba = im.convert("RGBA")
    return hashlib.sha256(rgba.tobytes()).hexdigest(), rgba.size


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--regen", action="store_true")
    args = ap.parse_args()
    ensure_samples(args.regen)

    ref = json.loads((SAMPLES / "reference_manifest.json").read_text())
    data_dir = ROOT / ".selftest-4096-data"
    import shutil
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["APNG_DATA_DIR"] = str(data_dir)
    env["MALLOC_ARENA_MAX"] = "2"
    env["PYTHONUNBUFFERED"] = "1"

    print(f"== 启动 gunicorn（与 Docker CMD 一致）端口 {port} ==")
    proc = subprocess.Popen(
        [sys.executable, "-m", "gunicorn", "-k", "gthread", "-w", "1",
         "--threads", "4", "-b", f"127.0.0.1:{port}", "--timeout", "600",
         "app.server:app"],
        cwd=str(ROOT), env=env,
        stdout=open(data_dir / "server.log", "wb"), stderr=subprocess.STDOUT,
    )
    sess = requests.Session()
    rss_detail = {}
    peak_mib = 0.0
    try:
        healthy = False
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                if sess.get(base + "/healthz", timeout=3).ok:
                    healthy = True
                    break
            except requests.RequestException:
                time.sleep(1)
        check("服务启动并通过 /healthz", healthy, f"pid={proc.pid}")
        if not healthy:
            return finish(1)

        # ------------------------------------------------------------ 好片上传
        good = SAMPLES / "intro_4096_3frame.apng"
        t0 = time.time()
        with good.open("rb") as fh:
            r = sess.post(base + "/api/upload",
                          files={"file": (good.name, fh, "application/octet-stream")},
                          timeout=(10, 300))
        up = r.json() if r.content else {}
        up_dt = time.time() - t0
        check("4096 三帧好片上传返回 200", r.status_code == 200 and up.get("ok") is True,
              f"status={r.status_code} 处理耗时 {up_dt:.1f}s")
        job = up.get("job") or {}
        jid = job.get("job_id", "")
        cv = job.get("canvas", {})
        check("画布为 4096×4096 / 8bit / RGBA / 非隔行",
              cv.get("width") == 4096 and cv.get("height") == 4096
              and cv.get("bit_depth") == 8 and cv.get("color_type") == 6
              and cv.get("interlace") == 0, json.dumps(cv, ensure_ascii=False))
        check("选帧编号为 1..3（三帧全部进入选帧列表）",
              job.get("animation_frame_count") == 3
              and [f["frame_no"] for f in job.get("picker_frames", [])] == [1, 2, 3]
              and len(job.get("all_frames", [])) == 3,
              f"count={job.get('animation_frame_count')}")

        metrics = job.get("metrics", {})
        check("manifest 记录逐帧出图耗时（output_ms）",
              len(metrics.get("frame_output_ms", [])) == 3
              and all(isinstance(v, (int, float)) and v > 0
                      for v in metrics.get("frame_output_ms", [])),
              json.dumps({k: metrics.get(k) for k in
                          ("frame_output_ms", "frame_output_ms_avg",
                           "frame_output_ms_max", "processing_ms")}, ensure_ascii=False))
        check("manifest 记录额外暂存峰值字节数",
              isinstance(metrics.get("scratch_peak_bytes"), int)
              and metrics["scratch_peak_bytes"] > 0,
              f"scratch_peak={metrics.get('scratch_peak_bytes')} B "
              f"({metrics.get('scratch_peak_mib')} MiB)")

        # ----------------------------------------------- 逐帧下载 + RGBA 像素核对
        mismatches = []
        for i, fe in enumerate(ref["frames"]):
            rr = sess.get(base + f"/api/jobs/{jid}/frame/{i}.png", timeout=120)
            if rr.status_code != 200 or rr.headers.get("Content-Type") != "image/png":
                mismatches.append((i, f"http {rr.status_code}"))
                continue
            sha, size = png_rgba_sha(rr.content)
            if size != (4096, 4096) or sha != fe["sha256_raw_rgba"]:
                mismatches.append((i, f"size={size} sha={sha[:12]}"))
        check("三帧下载图逐帧 RGBA 与独立参考完全一致（含 Up 首行/PREVIOUS/局部 OVER）",
              not mismatches, f"不一致={mismatches}")

        # 首行 Up 不串色：下载第 1 帧，直接核对首行=红、末行=蓝
        rr = sess.get(base + f"/api/jobs/{jid}/frame/0.png", timeout=120)
        im0 = Image.open(io.BytesIO(rr.content)).convert("RGBA")
        px0 = im0.load()
        top = list(px0[0, 0]); bottom = list(px0[4095, 4095])
        check("第一帧首行 Up 反滤波不串色（首行红、末行蓝）",
              top == [200, 32, 40, 255] and bottom == [24, 64, 210, 255],
              f"top={top} bottom={bottom}")

        # PREVIOUS：第 2 帧整幅琥珀；第 3 帧矩形外仍是第 1 帧底图、矩形内为 OVER 结果
        rr = sess.get(base + f"/api/jobs/{jid}/frame/1.png", timeout=120)
        im1 = Image.open(io.BytesIO(rr.content)).convert("RGBA")
        px1 = im1.load()
        check("第二帧（DISPOSE_PREVIOUS）照常出图为整幅琥珀",
              list(px1[0, 0]) == [240, 176, 24, 255]
              and list(px1[4095, 4095]) == [240, 176, 24, 255],
              f"0,0={list(px1[0,0])}")
        rr = sess.get(base + f"/api/jobs/{jid}/frame/2.png", timeout=120)
        im2 = Image.open(io.BytesIO(rr.content)).convert("RGBA")
        px2 = im2.load()
        f3 = ref["frames"][2]["frame3_checks"]
        rect = ref["frame3_rect"]
        inside = list(px2[rect["x"], rect["y"]])
        out_top = list(px2[0, 0]); out_bot = list(px2[4095, 4095])
        check("第三帧在还原后的底图上局部 OVER（矩形内 OVER、矩形外回退第 1 帧）",
              inside == f3["inside_rect_top_left"]
              and out_top == f3["outside_rect_matches_frame1_top"]
              and out_bot == f3["outside_rect_matches_frame1_bottom"],
              f"inside={inside} outside_top={out_top} outside_bottom={out_bot}")

        # 按原编号 1..3 用 picker 端点来回预览/下载
        walk = [1, 3, 2, 3, 1]
        walk_bad = []
        for no in walk:
            rr = sess.get(base + f"/api/jobs/{jid}/picker/{no}.png", timeout=120)
            if rr.status_code != 200:
                walk_bad.append((no, rr.status_code)); continue
            sha, _ = png_rgba_sha(rr.content)
            if sha != ref["frames"][no - 1]["sha256_raw_rgba"]:
                walk_bad.append((no, "sha"))
        check("按原编号 1..3 来回 picker 预览全部正确", not walk_bad, f"bad={walk_bad}")
        rr = sess.get(base + f"/api/jobs/{jid}/picker/2.png", params={"dl": 1}, timeout=120)
        check("picker 下载返回 attachment PNG",
              rr.status_code == 200 and "attachment" in rr.headers.get("Content-Disposition", "")
              and rr.content[:8] == b"\x89PNG\r\n\x1a\n",
              rr.headers.get("Content-Disposition", ""))

        # 采样下载期间的 worker 峰值 RSS
        wpid = (child_pids(proc.pid) or [proc.pid])[0]
        peak_mib = max(peak_mib, (status_field(wpid, "VmHWM") or 0) / 1024)

        # ------------------------------------------------------------ 截断坏片
        trunc = SAMPLES / "intro_4096_3frame.truncated.apng"
        with trunc.open("rb") as fh:
            r2 = sess.post(base + "/api/upload",
                           files={"file": (trunc.name, fh, "application/octet-stream")},
                           timeout=(10, 120))
        err = (r2.json() if r2.content else {}).get("error", {})
        check("末帧 fdAT 截断副本被拒收（422 TRUNCATED，中文报截断）",
              r2.status_code == 422 and err.get("code") == "TRUNCATED"
              and "截断" in (err.get("message") or ""),
              f"http={r2.status_code} code={err.get('code')}")

        jobs_after = sess.get(base + "/api/jobs").json().get("jobs", [])
        job_dirs = sorted(p.name for p in (data_dir / "jobs").iterdir())
        good_job_dir = data_dir / "jobs" / jid
        leftovers = list(good_job_dir.rglob("scratch")) + \
                     list(good_job_dir.rglob("*.bin")) + \
                     list(good_job_dir.rglob("*.tmp"))
        check("坏片不留新任务目录，且无 scratch/.bin/.tmp 暂存残留",
              len(jobs_after) == 1 and job_dirs == [jid] and not leftovers,
              f"job_dirs={job_dirs} leftovers={[str(p) for p in leftovers]}")

        rr = sess.get(base + f"/api/jobs/{jid}/frame/0.png", timeout=120)
        check("拒收坏片后，已收的好片仍能取图",
              rr.status_code == 200 and rr.content[:8] == b"\x89PNG\r\n\x1a\n",
              f"status={rr.status_code}")

        # ------------------------------------------------------------ 峰值 RSS
        time.sleep(1)
        for pid in [proc.pid] + child_pids(proc.pid):
            hwm = status_field(pid, "VmHWM")
            rss = status_field(pid, "VmRSS")
            role = "master" if pid == proc.pid else f"worker-{pid}"
            rss_detail[role] = {"vmhwm_mib": round((hwm or 0) / 1024, 1),
                                "vmrss_mib": round((rss or 0) / 1024, 1)}
            peak_mib = max(peak_mib, (hwm or 0) / 1024)
        api_rt = sess.get(base + "/api/runtime").json().get("runtime", {})
        check(f"收片与下载期间服务峰值 RSS ≤ {RSS_BUDGET_MIB} MiB",
              peak_mib <= RSS_BUDGET_MIB,
              f"实测 VmHWM 峰值={peak_mib:.1f} MiB；/api/runtime={api_rt.get('rss_peak_mib')}；"
              f"明细={json.dumps(rss_detail, ensure_ascii=False)}")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()

    return finish(0 if all(c["ok"] for c in CHECKS) else 1,
                  extra={"metrics": metrics, "rss_detail": rss_detail,
                         "rss_peak_mib": round(peak_mib, 1)})


def finish(code: int, extra: dict | None = None) -> int:
    passed = sum(1 for c in CHECKS if c["ok"])
    result = {"passed": passed, "total": len(CHECKS),
              "all_passed": passed == len(CHECKS), "checks": CHECKS}
    if extra:
        result.update(extra)
    RESULT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print(f"\n== 4096 自测结果：{passed}/{len(CHECKS)} 通过；峰值 RSS={result.get('rss_peak_mib')} MiB ==")
    print(f"== 详细结果写入 {RESULT_JSON} ==")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
