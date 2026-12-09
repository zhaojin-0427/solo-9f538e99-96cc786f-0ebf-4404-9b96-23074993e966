# APNG 选帧台 · 旧字幕机待机图导出（Flask）

旧字幕机只认静态 PNG。导播在网页上传 APNG 片头后，可以**来回选帧、预览、下载**
按 APNG 混合/处置规则还原出来的**整幅、含透明度的 8 位 RGBA PNG**。
服务对坏文件整片拒收并给出中文原因，且单个坏文件不会影响后续上传。

> **本轮修复（上沿串色 + 4096 内存超预算）见文末「十一、本轮修复与实测」。**
> 核心两点：① 帧矩形首行严格按 PNG 规则把 prior row 当全 0，反滤波不再混入
> 矩形末行/上一帧像素；② 解码/合成/出图全链路改为**逐行流式**，4096² 样片
> 服务 worker 峰值 RSS 实测 **94.7 MiB ≤ 160**。

- 后端：Flask 3 + gunicorn；APNG/PNG 解析、反滤波、合成、PNG 编码全部用
  **Python 标准库**实现（`app/apng.py`），不依赖 Pillow/ImageMagick 运行。
- 前端：原生 HTML/CSS/JS（无构建步骤、无外部 CDN），拖放上传、进度、
  封面卡、大预览、上一帧/下一帧/首尾/跳号/键盘方向键/自动播放、胶片条、下载。
- 交付：`Dockerfile` + `docker-compose.yml`，`docker compose up --build` 即可启动。

---

## 一、做成的功能

1. **上传与解析**：multipart 字段 `file`（兼容字段名 `apng`，并兼容别名路径
   `POST /upload`）；文件分块落盘后流式解析，不把上传内容整体读进内存。
2. **严格按 APNG 规范还原播放画面**：
   - 校验 PNG 签名；逐块读取并校验 **CRC32**（IHDR/acTL/fcTL/IDAT/fdAT/IEND 及辅助块）；
   - 解析 IHDR，仅接受 **非隔行（interlace=0）、8 位、color type=6（RGBA）**，
     其余画像返回明确的“不支持格式”原因；
   - 解析 `acTL.num_frames/num_plays` 与每个 `fcTL` 的矩形、延迟、
     `dispose_op`（NONE/BACKGROUND/PREVIOUS）、`blend_op`（SOURCE/OVER）；
   - 支持 IDAT（首帧默认图）与多个 `fdAT`（含同一帧拆成多个 fdAT 块、
     fdAT 内 4 字节序列号）；实现 PNG 全部 5 种行滤波器（None/Sub/Up/Average/Paeth），
     **逐行流式反滤波**：每个帧矩形是独立 PNG，其首行 prior row 严格按全 0 处理，
     绝不读取矩形外/上一帧字节（修复上沿串色，详见第十一节）；
   - **全链路逐行流式**：`zlib.decompress(..., max_length=一行)` 限流解压，
     边解压边反滤波边合成，进程内任意时刻只保留单行像素，整帧 raw 从不驻留内存；
   - 合成规则：SOURCE 整矩形替换（含 alpha）；OVER 标准 source-over；
     DISPOSE_PREVIOUS 先把矩形底图**按行落盘暂存**再在帧显示后按行还原（不占大块内存）；
     DISPOSE_BACKGROUND 清空矩形为透明；
   - 每一帧还原结果立即用**流式分块 IDAT** 编码为整幅画布 PNG 写入任务目录，
     并生成 320px 缩略图；进程内不保存全部帧像素；
   - manifest 记录每帧 `output_ms`（出图耗时）与任务级 `metrics.scratch_peak_bytes`
     （额外暂存峰值字节数，不含交付用帧/缩略图 PNG）。
3. **选帧页**：胶片条 + 主预览 + 帧号跳转 + 首尾/上下帧 + 键盘 ←/→/Home/End +
   按帧延迟自动播放；显示每帧矩形、处置、混合、延迟等参数；棋盘格背景表现透明度。
4. **下载待机图**：任意选中帧下载 `2048×2048`（或源画布尺寸）整幅 RGBA PNG，
   `Content-Disposition: attachment`，文件名含任务与帧号；封面可单独下载。
5. **独立封面不计入动画帧号**（详见下节“编号约定”）。
6. **四类硬性错误 + 扩展错误，整片拒收、服务继续**：
   `BAD_SIGNATURE`、`CRC_MISMATCH`（明确到第几个块、类型、偏移、记录/计算 CRC）、
   `RECT_OUT_OF_BOUNDS`（给出矩形与画布边界）、`TRUNCATED`（缺多少字节/缺 IEND/
   帧长度不符），以及 `UNSUPPORTED_FORMAT`、`STRUCTURE`、`DECODE_ERROR`、
   `NO_FILE`、`FILE_TOO_LARGE` 等。拒收时删除本次任务目录并返回 HTTP 422 JSON；
   路由内兜底捕获一切异常，gunicorn worker 不退出，可立刻上传下一份。
7. **好坏样片生成脚本** `scripts/generate_samples.py`（纯标准库；根目录另有
   等价垫片 `generate_samples.py`）：生成任务要求的 **2048×2048、120 动画帧、
   含局部帧与全部还原操作**的主样片、标准 120 帧 APNG、静态封面 PNG、
   8 种坏样片，以及逐帧参考哈希清单 `samples/manifest.json` 和参考帧 PNG。
8. **端到端自测** `tests/selftest.py`：以与 Docker 相同的 gunicorn 命令拉起服务，
   跑上传→120 帧逐帧像素比对→来回选帧→下载→8 种坏样片→坏后恢复→静态 PNG→
   删除任务→RSS 测量，共 35 项断言。

### 封面与帧号约定（重要）

APNG 规范里，文件的 IDAT 默认图就是第 0 个 `fcTL` 帧（静态 PNG 看图器显示的封面）。
本服务把它同时作为**独立封面**资源（`cover` / `/cover.png` / 页面封面卡）。

为落实“独立封面不计入动画帧号”，随附主样片 `good_intro.apng` 在 acTL 之后写了一个
**私有 ancillary 块 `cvMn`**（`cover_excluded_from_numbering: true`）声明编号约定：

- 文件共 **121 个 fcTL**：索引 0 = 独立封面（整幅海报），索引 1..120 = **120 个动画帧**；
- API/页面的选帧列表 `picker_frames` 为这 120 个动画帧，`frame_no` 1..120，
  分别映射 APNG 全序列索引 1..120；`animation_frame_count = 120`；
- 封面单独暴露为 `cover`（索引 0），不计入 `picker_frames`。

对**不带 `cvMn` 标记的普通 APNG**（例如 `good_standard_120.apng`，严格 120 个 fcTL），
服务按规范把**全部帧**放入选帧列表（`frame_no = index+1`，共 120），
索引 0 同时标注为“默认封面/首帧”，保证任意标准 APNG 的帧数都不丢。
未知辅助块（含 `cvMn`）对标准解码器无影响，仅被本服务读取。

---

## 二、目录结构

```
/workspace
├── Dockerfile                  # python:3.11-slim + Flask/gunicorn，CMD 与自测一致
├── docker-compose.yml          # 8000 端口、/data 命名卷、健康检查
├── requirements.txt            # 运行依赖（Flask、gunicorn，已按实测版本锁定）
├── requirements-test.txt       # 仅自测用（requests/Pillow/PyYAML）
├── generate_samples.py         # 根目录垫片：等价于 scripts/generate_samples.py
├── scripts/
│   ├── generate_samples.py     # 2048 好/坏样片 + 参考哈希生成器（纯标准库）
│   └── generate_4096_sample.py # 4096² 三帧验收样片 + 截断坏片 + 参考（纯标准库）
├── app/
│   ├── __init__.py
│   ├── apng.py                 # 流式分块/CRC/逐行反滤波/合成/分块IDAT编码/缩略图/manifest
│   ├── server.py               # Flask 路由、错误处理、gunicorn 入口 app.server:app
│   └── static/
│       ├── index.html          # 选帧页
│       ├── style.css
│       └── app.js              # 上传/选帧/播放/下载交互
├── tests/
│   ├── selftest.py             # 2048 端到端 + 像素比对 + RSS（35 项）
│   ├── selftest_4096.py        # 4096 三帧 + 截断拒收 + RSS（16 项）
│   └── test_unfilter.py        # 反滤波首行 prior=0 单元测试（守住上沿串色 bug）
├── samples/                    # 2048 样片与 manifest（gitignore，脚本可重建）
├── samples_4k/                 # 4096 三帧样片/截断片/参考（gitignore，脚本可重建）
├── selftest_result.json        # 2048 自测结构化结果
└── selftest_4096_result.json   # 4096 自测结构化结果
```

运行期数据：`<APNG_DATA_DIR>/jobs/<job_id>/`，内含
`manifest.json`、`frames/frame_XXXX.png`（每帧整幅还原图）、
`thumbs/thumb_XXXX.png`（320px 缩略图）；原始上传解析后即删除。
Docker 中 `APNG_DATA_DIR=/data`，由命名卷 `apng-data` 持久化。

---

## 三、启动方式

### 方式 A：Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
# 健康检查：curl http://localhost:8000/healthz
```

Compose 已配置：端口 `8000:8000`、命名卷 `apng-data:/data`、
`MALLOC_ARENA_MAX=2`（抑制 glibc 多 arena 导致的 RSS 虚高）、
gunicorn `-k gthread -w 1 --threads 4 --timeout 600`、容器内 healthcheck。

在容器内也可以生成样片并自测（自测依赖见 `requirements-test.txt`，
运行镜像默认不装测试依赖）：

```bash
docker compose exec apng-frame-picker python scripts/generate_samples.py --output /data/samples
```

### 方式 B：本地 Python 直接运行（本仓库实测方式）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/gunicorn -k gthread -w 1 --threads 4 -b 0.0.0.0:8000 \
    --timeout 600 app.server:app
# 或开发模式：.venv/bin/python -m app.server
```

> 本开发沙箱的系统 Python 为 3.11.2 且无 pip/ensurepip，
> 我们通过 `get-pip.py` 在 `.venv` 中安装了与 `requirements.txt` 相同的版本完成全部实测。

---

## 四、网页使用流程

1. 打开 `http://localhost:8000`；
2. 把 `samples/good_intro.apng` 拖入上传区（或点击选择），点“上传并解析”；
   主样片在本机约 **18–19 秒**完成 121 帧还原（页面有进度与“逐帧还原中”提示）；
3. 上方元信息显示画布 `2048×2048 · RGBA · 8 位 · 非隔行`、动画帧 `120`；
4. 右侧“独立封面”卡可直接预览/下载封面；
5. 中间大预览区用 `⏮ ◀ 帧号跳转 ▶ ⏭`、方向键或胶片条**来回选帧**，
   可点“▶ 播放”按帧延迟轮播；
6. 点“⬇ 下载待机图 PNG”得到当前帧的整幅 RGBA PNG（棋盘格即透明区域），
   可直接导入旧字幕机。
7. 若上传坏文件，红色面板显示错误码与中文原因；重新选择文件即可继续。

---

## 五、HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 选帧页 |
| GET | `/healthz` | 健康检查 |
| GET | `/api/runtime` | 服务进程当前/峰值 RSS（MiB，预算 160） |
| POST | `/api/upload`（别名 `/upload`） | multipart 字段 `file`；成功返回 `{ok:true, job:{...}}`，失败 422 `{ok:false,error:{code,message,...}}` |
| GET | `/api/jobs` | 任务列表 |
| GET | `/api/jobs/<jid>/manifest` | 完整清单（含每帧参数、哈希、URL） |
| GET | `/api/jobs/<jid>/frame/<index>.png` | 按 APNG 全序列 0 基索引取整幅还原图；`?dl=1` 触发下载 |
| GET | `/api/jobs/<jid>/picker/<frame_no>.png` | 按选帧编号（封面规则后的 1..N）取图；`?dl=1` |
| GET | `/api/jobs/<jid>/cover.png` | 独立封面（索引 0） |
| GET | `/api/jobs/<jid>/thumb/<index>.png` | 320px 缩略图 |
| DELETE | `/api/jobs/<jid>` | 删除任务及其磁盘文件 |

示例：

```bash
# 上传
curl -sS -F "file=@samples/good_intro.apng" http://localhost:8000/api/upload | jq .job.job_id
# 下载第 42 个动画帧（整幅 RGBA PNG）
curl -OJ "http://localhost:8000/api/jobs/<jid>/picker/42.png?dl=1"
# 坏文件（返回 422 与原因）
curl -i -F "file=@samples/bad_rect.apng" http://localhost:8000/api/upload
```

上传响应 `job` 中关键字段：`canvas`、`apng`、`cover`、`picker_frames`、
`all_frames`、`animation_frame_count`、`cover_excluded_from_numbering`、
`metrics`（处理/出图耗时、额外暂存峰值、RSS 预算）；每个帧条目含 `output_ms`
（该帧整幅 PNG+缩略图出图毫秒），并自带 `urls.full / urls.thumb / urls.download`
（动画帧另有 `urls.picker / urls.picker_download`）。

---

## 六、样片脚本

### 6.1 2048 主样片与坏片集

```bash
python3 scripts/generate_samples.py [--output samples] [--frames 120] [--size 2048]
# 根目录垫片等价：python3 generate_samples.py
```

### 6.2 4096×4096 三帧验收样片（本轮新增）

```bash
python3 scripts/generate_4096_sample.py [--output samples_4k]
```

产出（独立空目录，与下载数据隔离）：`intro_4096_3frame.apng`（三帧好片，
第一帧首行 Up、首末行异色；第二帧整幅 PREVIOUS；第三帧局部 OVER）、
`intro_4096_3frame.truncated.apng`（末帧 fdAT 中段截断坏片）、
`reference_manifest.json` 与 `reference_frame_0..2.png`（独立参考合成）。
详见第十一节。

### 6.3 2048 产物清单

`--frames 120 --size 2048`（默认）产出：

| 文件 | 说明 |
|---|---|
| `good_intro.apng` | **任务主样片**：2048²、非隔行 8 位 RGBA；独立封面 1 帧（IDAT，带 `cvMn` 标记）+ 120 动画帧（共 121 fcTL，约 0.74 MiB）。含移动数字徽章（280–440px 局部矩形、沿轨迹移动）、1792×180 字幕条、(0,0) 与右下角贴边帧、4 个整幅关键帧（SCENE 01/02/03/FINALE 120）；dispose 周期覆盖 NONE/BACKGROUND/PREVIOUS（52/20/48 帧），blend 奇偶覆盖 SOURCE/OVER；关键帧大 fdAT 拆两块以覆盖多 fdAT 路径 |
| `good_standard_120.apng` | 严格标准 APNG：`acTL.num_frames=120`、120 fcTL、无标记，内容同类 |
| `plain_cover.png` | 独立静态 2048² RGBA PNG（验证普通 PNG 上传） |
| `expected/frame_XXXX.png` | 11 张参考还原帧（封面与代表帧，可目检） |
| `manifest.json` | 两个好样片每帧的参考 raw-RGBA SHA-256、矩形、dispose/blend、延迟 |
| `bad_signature.apng` | 签名被替换为 `NOTPNG!!` |
| `bad_crc_fctl.apng` / `bad_crc_fdat.apng` | 破坏一个 fcTL / fdAT 的 CRC 字段 |
| `bad_rect.apng` | fcTL width 改为 2049（**重算 CRC**，确保命中越界而非 CRC） |
| `bad_truncated.apng` | 整文件截断一半（截断在晚段 fdAT 中） |
| `bad_truncated_frame.apng` | 精确截在第 3 个 fcTL 的 CRC 之后（缺帧数据/ IEND） |
| `bad_truncated_data.apng` | 截在第一个 fdAT 数据块中间 |
| `bad_interlaced.apng` | IHDR interlace 置 1（**重算 CRC**） |

---

## 七、自测与实测结果

自测命令（在已安装 `requirements.txt` 与 `requirements-test.txt` 的 venv 中）：

```bash
.venv/bin/python tests/selftest.py            # 使用 samples/ 现有样片
.venv/bin/python tests/selftest.py --regen    # 先重新生成样片
```

最近一次完整运行（最终代码树，gunicorn `-k gthread -w 1 --threads 4`，
与 Docker CMD 相同）结果：**35/35 项通过，退出码 0**；结构化结果见
`selftest_result.json`。关键实测：

| 项目 | 实测结果 |
|---|---|
| 服务启动/健康检查/首页/静态 JS/`/upload` 别名 | 全部通过（gunicorn 1s 内就绪） |
| 主样片上传解析（121 fcTL、2048²） | HTTP 200，服务端处理 **18.5 s**（本机 12 核容器） |
| 清单计数 | `all_frames=121`、`picker_frames=120`、`cover.index=0`、`cover_excluded=True`；帧号 1..120 ↔ 索引 1..120 |
| **120 个动画帧下载后像素比对** | 用 Pillow 解码下载 PNG 为 RGBA，与 `samples/manifest.json` 中**独立参考合成器**的逐帧 SHA-256 比对：**0 个不一致**；120 次下载+解码耗时 8.2–9.1 s |
| 封面像素比对 | 与参考封面哈希一致，2048×2048 RGBA |
| 来回选帧序列 `1→120→2→119→30→90→60→48→1→120→42→7→119` | 全部 200 且像素哈希正确 |
| 下载响应 | `Content-Disposition: attachment; filename=apng-frame-<jid>-anim-042.png`，PNG 签名正确 |
| 缩略图 | 320×320 RGBA |
| 8 种坏样片 | 全部 HTTP 422、`ok=false`，错误码分别为 `BAD_SIGNATURE / CRC_MISMATCH×2 / RECT_OUT_OF_BOUNDS / TRUNCATED×3 / UNSUPPORTED_FORMAT`，中文原因含“签名/CRC/越界/截断/隔行” |
| 坏文件后服务延续 | 8 个坏样片连续拒收后，再次上传主样片 200（18.3 s）；普通 `plain_cover.png` 200 且像素一致；DELETE 任务后清单 404 |
| 404/越界 | 未知任务、越界帧索引均返回 JSON 404 |
| **服务进程峰值 RSS** | gunicorn **worker VmHWM = 108.8 MiB**（`/api/runtime` 自报同为 108.8；前两次完整运行 109.2 / 108.9），worker 当前 VmRSS ≈ 64 MiB；master VmHWM ≈ 22.6 MiB。**≤ 160 MiB 预算，余量约 51 MiB**（多次独立完整运行稳定在 109 MiB 上下） |

解析器单进程基准（不含 Flask）：处理主样片约 19 s、`ru_maxrss` 峰值
约 66–82 MiB（随 PNG 编码缓冲优化略有变化）。

**第三方库交叉验证**：Pillow 11.3 能识别主样片 `n_frames=121`；对
封面、贴边 SOURCE 帧、关键帧（索引 0/1/30/120），Pillow 解出的画面与本服务
输出**逐像素 0 差异**。对少数半透明 OVER 帧，Pillow 自带 APNG 合成走
`paste(..., mask=RGBA)` 的近似路径，结果 alpha 停留在源帧 alpha（例如不透明
封面之上的半透明徽章处仍为 215 而非规范 source-over 应得的 255）；
本服务采用规范的非预乘 source-over 整数公式，并与 `generate_samples.py`
中**另写的一套参考合成器**在全部 241 帧（主样片 121 + 标准样片 120）上
哈希完全一致，因此以规范实现与独立参考为准。ImageMagick 6 此构建的
APNG coder 仅导出默认帧，未作为合成依据。

---

## 八、为什么 RSS 能稳定 ≤ 160 MiB（4096² 也达标）

- 全任务只有**一张**画布 `bytearray`（4096² 时 ≈ 64 MiB），逐帧复用；
- **逐行流式解压**：`decompress(..., max_length=一行)` 每次至多产出一行，
  进程内只剩“单行重建缓冲 + 不足一行的 pending + 未喂完的压缩残字节”，
  整帧 raw（4096² 时本会 ~67 MiB）从不驻留内存；
- **逐行流式出图**：每行喂 zlib，IDAT 攒满 1 MiB 即 flush 成块写盘，
  不再分配整幅 `filtered`（旧实现另占 ~67 MiB）也不攒整条压缩流；
- `DISPOSE_PREVIOUS` 底图**按行落盘**到 `jobs/<jid>/scratch/`、还原后即删，
  不为整幅 PREVIOUS 在内存常驻第二张 64 MiB（代价是计入磁盘“额外暂存峰值”，
  4096 实测 64.15 MiB，已在 manifest `metrics` 记录）；
- 不在内存保存任何帧的还原结果：每帧合成后立即写 `jobs/<jid>/frames/`，
  选帧/下载由 Flask `send_from_directory` 走文件发送，下载本身不缓冲像素；
- 上传用 `FileStorage.save` 分块落盘，不 `read()` 整个文件；
- 缩略图逐像素最近邻生成（输出仅 320²），不引入 numpy/Pillow 运行时；
- 运行镜像只装 Flask+gunicorn（无 Pillow/numpy），gunicorn 单 worker、
  `MALLOC_ARENA_MAX=2`；实测 **4096² 三帧 worker 峰值 94.7 MiB、2048 主样片 49.4 MiB**。

---

## 九、已知限制与待补项

1. **本开发沙箱没有 Docker CLI / daemon（也无 sudo）**，因此未能在本机实际执行
   `docker compose up --build`；已用与 Dockerfile CMD **完全相同的 gunicorn 参数**
   在 Python 3.11.2 + 锁定依赖的 venv 中完成全链路自测（35/35、RSS 达标）。
   交付到带 Docker 的评测机后，建议先跑 `docker compose up --build` 复验镜像构建
   与健康检查（Dockerfile 仅使用官方 `python:3.11-slim` 与 PyPI 依赖）。
2. 输入画像严格限定为**非隔行 8 位 RGBA**；8 位 RGB/索引色/灰度或 Adam7 隔行会被
   明确拒收（样片 `bad_interlaced.apng` 覆盖隔行路径）。如需兼容 RGB，可在
   IHDR 校验后把 `color_type=2` 行按 3 字节解码并扩成 RGBA（改动集中在
   `process_apng` 的期望长度与反滤波 bpp）。
3. 上传解析为**同步**处理：主样片约 19 s（评测机 CPU 若更慢可能更长），
   gunicorn timeout 设为 600 s，前端 XHR 超时 10 分钟并显示处理提示；
   若后续要支持更大/更多样片，可改为“上传即返回 job_id + 后台线程 +
   `/api/jobs/<jid>/status` 轮询”。
4. 服务无鉴权/多租户/上传配额（仅有 300 MiB 大小上限）；任务文件保存在
   Compose 命名卷，可通过 `DELETE /api/jobs/<jid>` 清理或 `docker compose down -v` 清空。
5. 本环境无可用浏览器二进制，未做真实浏览器自动化点击；前端已通过
   `node --check` 语法检查、静态资源 200 与后端 API 全流程联调。
6. `cvMn` 封面标记是本项目为“独立封面不计入帧号”引入的私有约定块；
   不带标记的标准 APNG 按全部 fcTL 帧编号（见第一节说明）。

---

## 十、完工核对（本次改动文件）

新增/修改（均在 `/workspace`，git 工作区当前未提交，按约定未自动 commit）：

- `app/apng.py`：APNG 解析、CRC、校验、反滤波、合成、PNG/缩略图编码、manifest；
- `app/server.py`：Flask 应用、全部路由、JSON 错误、RSS 接口、gunicorn 入口；
- `app/static/index.html`、`app/static/style.css`、`app/static/app.js`：选帧网页；
- `scripts/generate_samples.py`、`generate_samples.py`：好坏样片生成器与垫片；
- `tests/selftest.py`：35 项端到端自测；
- `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`.gitignore`；
- `requirements.txt`、`requirements-test.txt`；
- `samples/`（生成的 11 个样片 + `manifest.json` + 参考帧，可用脚本重建）、
  `selftest_result.json`（自测结果）。

自测复现：`.venv/bin/python tests/selftest.py`（应输出 `35/35 通过`、
`峰值 RSS 约 49 MiB`；最近一次结果见 `selftest_result.json`）。

---

## 十一、本轮修复与实测（上沿串色 + 4096 内存超预算）

### 11.1 修复了什么

1. **上沿串色（反滤波首行 prior 用错）**
   - 旧实现把每个帧矩形的滤波数据当成一整段，首行遇到 Up/Average/Paeth 时
     用 `(r-1)*stride` 取“上一行”——首行该下标为负，Python 负索引会读到本矩形
     **之前**的字节：可能是上一帧的末行像素或矩形外残留，导致首行被污染串色。
   - 修复：每个帧矩形按独立 PNG 处理，**首行 prior row 一律视为全 0**
     （`unfilter_row_typed(..., prev_row=None)`）；非首行的 prior 才是本矩形内的
     上一重建行。Sub 只用本行左邻，天然不受影响。新增 `tests/test_unfilter.py`
     在缓冲前后塞入脏字节做 800+ 组参考校验，并验证该测试能抓住旧 bug。

2. **4096×4096 选帧超 160 MiB（全链路逐行流式化）**
   - 旧路径会同时驻留：64 MiB 画布 + 整帧解压 `raw`（~67 MiB）+ PNG 编码的整幅
     `filtered`（~67 MiB）+ 整条压缩流，峰值轻松突破 160 MiB。
   - 修复后改为**逐行流式**：
     - 解压 `zlib.decompressobj.decompress(data, max_length=row_stride)`，每次至多
       产出一行，未消费压缩字节经 `unconsumed_tail` 回灌，整帧 raw 从不落地；
     - 凑齐一行即反滤波并按 SOURCE/OVER 单行合成到唯一画布；
     - 出图用 `write_rgba_png` 逐行喂 zlib、攒满 1 MiB 就 flush 成一个 IDAT 块
       （多 IDAT 是合法 PNG，已用 Pillow 严格解码逐像素核对）；
     - `DISPOSE_PREVIOUS` 的底图改为**按行落盘到 `jobs/<jid>/scratch/`**，
       出图后按行读回还原、读完即删，不再为整幅 PREVIOUS 常驻 64 MiB 内存。

3. **PREVIOUS 语义校正**：底图在该帧 fcTL 到达（任何像素写入）**之前**保存，
   保证“标记 PREVIOUS 的帧照常出图，下一帧在还原后的底图上合成”。

### 11.2 新增 4096 三帧验收样片脚本

`scripts/generate_4096_sample.py`（纯标准库，输出到独立空目录 `samples_4k/`）：

- 画布 **4096×4096、非隔行 8 位 RGBA、共 3 帧**；
- **第一帧**：上/中/下三段纯色（首行红、末行蓝，颜色不同），**首行滤波器用 Up(2)**，
  直接钉死首行 prior=0 规则；
- **第二帧**：整幅琥珀覆盖，`dispose=PREVIOUS + SOURCE`（含 Up/Sub/Average 滤波器）；
- **第三帧**：只画一个 1280×960 局部矩形，半透明 `blend=OVER`（首行 Up、次行 Paeth），
  必须落在第二帧出图后**还原回的第一帧底图**上；
- 同时产出末帧 **fdAT 数据块中段截断**的坏片 `*.truncated.apng`、三帧独立参考
  合成哈希 `reference_manifest.json` 与参考 PNG；脚本自身逐行生成/压缩/合成，
  峰值 RSS 约 208 MiB（离线工具，不受服务 160 MiB 预算约束）。

```bash
.venv/bin/python scripts/generate_4096_sample.py --output samples_4k
```

### 11.3 实测结果（gunicorn `-k gthread -w 1 --threads 4`，与 Docker CMD 一致）

**4096 三帧验收 `tests/selftest_4096.py`：16/16 通过**（结果 `selftest_4096_result.json`）：

| 项目 | 实测 |
|---|---|
| 好片上传解析（3 帧、4096²） | HTTP 200，服务端处理约 **9.4–10.1 s** |
| 三帧下载图逐帧 RGBA | 与独立参考合成 SHA-256 **全部一致**（Pillow 解码逐像素） |
| 第一帧首行 Up | 首行 `[200,32,40,255]` 红、末行 `[24,64,210,255]` 蓝，**无串色** |
| 第二帧 PREVIOUS | 照常出图为整幅琥珀；第三帧矩形内为 OVER 结果、矩形外回退第一帧底图 |
| 按原编号 1..3 来回 picker 预览/下载 | 序列 `1→3→2→3→1` 全部 200 且像素正确，下载带 `attachment` |
| 逐帧出图耗时 `output_ms` | 约 298–332 ms/帧，均值约 312 ms（manifest 内可查） |
| 额外暂存峰值 `scratch_peak_bytes` | **67,267,285 B ≈ 64.15 MiB**（PREVIOUS 整幅底图落盘，出图后即删） |
| 末帧 fdAT 截断副本 | HTTP **422 TRUNCATED**，中文含“截断”；**不留新任务目录、无 scratch/.bin/.tmp 残留** |
| 坏片后已收好片 | 仍可正常下载三帧 PNG |
| **服务 worker 峰值 RSS（收片+下载全程）** | **VmHWM 94.7 MiB ≤ 160**（`/api/runtime` 自报 94.7），余量约 65 MiB |

**回归 `tests/selftest.py`：35/35 通过**；同一 2048²×121 帧主样片的 worker 峰值 RSS
由修复前约 109 MiB 降到 **49.4 MiB**。反滤波单元测试 `tests/test_unfilter.py`
全过，并确认注入旧负索引逻辑时测试会失败（即测试确实守住该 bug）。

### 11.4 复现命令

```bash
.venv/bin/python tests/test_unfilter.py     # 反滤波首行规则单元测试
.venv/bin/python tests/selftest_4096.py     # 4096 三帧 + 截断 + RSS（16 项）
.venv/bin/python tests/selftest.py          # 2048 全套回归（35 项）
```

### 11.5 待补项（沿用并更新）

1. 本沙箱仍无 Docker CLI/daemon，未能本机实跑 `docker compose up --build`；
   已用与 Dockerfile **完全相同**的 gunicorn 参数完成全链路自测，交付到带 Docker
   的机器后建议先 `docker compose up --build` 复验健康检查（镜像仅用官方
   `python:3.11-slim` + PyPI 依赖，Dockerfile 已 `COPY scripts/ tests/`，新脚本随镜像交付）。
2. 输入仍严格限定非隔行 8 位 RGBA；其余位深/颜色类型/Adam7 明确拒收。
3. 上传解析为同步处理（4096 三帧约 10 s），gunicorn timeout 600 s、前端 XHR 10 分钟；
   如需更大批量可改“后台任务 + 状态轮询”。
4. 离线生成器 `generate_4096_sample.py` 因需保留参考合成画布，峰值约 208 MiB，
   仅在生成样片时运行，不进入服务进程；服务热路径峰值以 94.7 MiB 为准。
5. 无浏览器二进制，前端经 `node --check` 与 API 全流程联调，未做真实浏览器点击自动化。
