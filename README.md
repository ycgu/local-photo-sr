# 便携式照片修复与超分辨率工具

这是一个便携式 Windows 桌面应用。程序调用 Google Gemini API 修复照片，并在本地还原原图的色调和光线，不需要独立显卡。

**当前压缩包是源码包。** 在 Windows 上按照下面的步骤构建一次后，就可以得到免安装的 EXE 便携版。照片会上传到 Gemini 进行修复，后续处理在本机完成。

## 快速使用桌面应用

1. 将压缩包完整解压到一个可写的文件夹，例如桌面或 U 盘上的文件夹。
2. 双击 `setup_windows.bat`。所有 Python 依赖只会安装到此文件夹内的 `.venv`，不会全局安装。需要已有的 Python 3.11 或更高版本；可从 [Python 官网](https://www.python.org/downloads/windows/) 获取。
3. 双击 `start_app.bat`，程序会以独立窗口打开，优先使用 Edge，其次是 Chrome。
4. 在界面中填写并保存 [Google AI Studio](https://aistudio.google.com/apikey) 的 Gemini API 密钥。API 使用单独的 API 额度。
5. 拖入或选择照片，设置修复选项后点击“开始修复”。完成后可拖动滑块对比原图与成品，切换 100% 查看，或打开输出文件夹、另存成品。

界面默认保留水印，需要时打开“移除可见水印”。每次处理都会自动保存成品。

## 构建免安装的 Windows EXE

1. 在 Windows 上运行一次 `setup_windows.bat`。
2. 双击 `build_exe.bat`。它会在本地虚拟环境中安装 PyInstaller，并构建便携版。
3. 生成位置为 `dist\PhotoRestore_Portable\`。双击其中的 `PhotoRestore.exe` 即可使用，运行时不需要安装 Python。
4. 复制或压缩**整个** `PhotoRestore_Portable` 文件夹，即可移动到另一台 Windows 电脑或其他可写位置。

PyInstaller 需要在 Windows 上构建 Windows 程序。重新构建时，之前的便携版会保留为 `dist` 下的备份文件夹。新构建不会自动复制旧的 `.env`；如需沿用密钥，可以手动复制。分享程序前，请删除或不要包含自己的 `.env`、`output` 和 `.cache`。

## 便携式文件说明

| 程序目录内的文件 | 内容 |
| --- | --- |
| `.env` | API 密钥和模型设置，不要分享给别人 |
| `ui.html` | 桌面应用界面 |
| `app_icon.ico`、`app_icon.png` | 应用图标 |
| `output\` | 默认保存所有修复成品 |
| `.cache\` | 临时图片和程序专用的浏览器缓存，关闭程序后可删除 |
| `.venv\` | 源码版使用的本地 Python 环境，EXE 版不需要 |
| `.tools\` | 未检测到系统 Python 时，由 `setup_windows.bat` 下载的便携工具和 Python |

程序启动和运行时不会主动把配置写入用户主目录、`%APPDATA%` 或 Windows 注册表。使用“另存成品”时，可以自行选择保存位置。请把程序放在可写目录，不要放在 `Program Files` 等受保护目录中。

## 卸载 / Uninstall

这是便携式程序，没有独立的卸载向导。先关闭程序窗口，再直接删除整个工具文件夹即可。`output\` 和 `restored\` 里的成品不会随程序自动清理，需要保留的图片请先自行备份。

如果 Windows 提示文件夹正在使用（“正在由其他程序使用”）或拒绝访问（“文件夹访问被拒绝”），先双击 `cleanup_env.bat`。它只会结束本文件夹 `.venv` / `.tools` 内的 Python 进程，以及仍占用本文件夹浏览器缓存的窗口，然后删除 `.venv`、`.tools` 和 `.cache`。它不会删除 `output\`、`restored\`、`.env` 或源码文件。清理完成后即可删除整个文件夹；若要重新安装，再运行一次 `setup_windows.bat`。

## 拖拽使用

- `run_restore.bat`：快速模式，默认输出 2K。
- `run_restore_tiled.bat`：极致细节模式，默认输出 2K。

可以一次拖入一张照片、多张照片或一个文件夹。处理文件夹时不会进入子文件夹。支持 JPG、PNG、WEBP、TIFF、BMP、AVIF、MPO、GIF 和 JPEG 2000（`.jp2` / `.j2k`）。部分相机或应用会把 MPO、AVIF 存成 `.jpg` / `.webp`，程序会按实际图片内容读取。iPhone 的 HEIC 照片请先导出为 JPG。

**两个拖拽脚本默认会移除可见水印。** 如果不想去水印，请使用下面的命令行（命令行默认保留水印），也可以在命令行调用拖拽脚本时追加 `--keep-watermark`：

```powershell
.\run_restore.bat "D:\照片\照片1.jpg" --keep-watermark
```

成品默认保存为内嵌 sRGB 色彩配置的 PNG。重复处理同一张照片时，会自动生成带编号的新文件，不会改动原图。

## 两种模式

| 模式 | 处理方式 | API 调用次数 | 2K 参考费用 |
| --- | --- | ---: | ---: |
| `direct`（默认） | 整张照片一次修复，再对齐并还原颜色 | 1 次 | 约 $0.05 |
| `tiled` | 先生成整张底图，再并行修复 4 个重叠分块并融合 | 通常 5 次 | 约 $0.25 |

以上为默认模型 `gemini-nano-banana-2.1` 的图像输出费用估算，未包含输入图片、思考过程及重试产生的费用。该模型 1K 约 $0.034/次，4K 约 $0.113/次；实际费用以 [Google 官方定价](https://ai.google.dev/gemini-api/docs/pricing) 为准。建议日常使用 `direct`，需要更多局部细节时再用 `tiled`。

## 分辨率与实际费用

可选 1K、2K、4K、6K、8K，成品长边分别为 1280、2560、3840、5120、7680 像素。在界面中选择 6K 或 8K 会自动切到“分块精修”，也可以手动切回“整图直出”。这两个档位仍以 4K 调用 Gemini，再由本地放大或拼接，因此 6K / 8K 的每次调用按 4K 计费。命令行使用这两个档位时，建议同时指定 --mode tiled。处理这类大图会占用较多内存。

每张照片处理完成后，界面和日志会显示该照片的 API 费用，按 Gemini 返回的 token 用量计算。若 API 没有返回完整用量，则显示估算费用。日元和人民币金额按固定参考汇率换算（1 美元 ≈ 155 日元 ≈ 7.2 元人民币），最终账单以 Google 为准。重试时如果模型返回了计费内容，也会累计到同一张照片中。

## 命令行示例

在工具文件夹打开 PowerShell：

```powershell
# 快速修复一张照片
.\.venv\Scripts\python.exe .\restore_photo.py "D:\照片\照片1.jpg"

# 批量处理文件夹，输出 JPG 到指定位置
.\.venv\Scripts\python.exe .\restore_photo.py "D:\照片" -o "D:\修复结果" --format jpg

# 分块修复，额外保存 100% 原始像素特写
.\.venv\Scripts\python.exe .\restore_photo.py "D:\照片\照片1.jpg" --mode tiled --grid 2x2 --save-closeup

# 分块输出 8K
.\.venv\Scripts\python.exe .\restore_photo.py "D:\照片\照片1.jpg" --mode tiled --size 8K

# 输出 4K
.\.venv\Scripts\python.exe .\restore_photo.py "D:\照片\照片1.jpg" --size 4K

# 按原图放大 1.5 倍，或指定输出长边
.\.venv\Scripts\python.exe .\restore_photo.py "D:\照片\照片1.jpg" --scale 1.5
.\.venv\Scripts\python.exe .\restore_photo.py "D:\照片\照片1.jpg" --max-side 2000

# 指定水印位置并去除水印
.\.venv\Scripts\python.exe .\restore_photo.py "D:\照片\照片1.jpg" --remove-watermark --wm-box 0.70,0.90,1,1

# 减少颜色校正，保留更多模型生成的颜色
.\.venv\Scripts\python.exe .\restore_photo.py "D:\照片\照片1.jpg" --color-strength 0.7
```

macOS 或 Linux 可运行 `python3 -m venv .venv`，再运行 `.venv/bin/pip install -r requirements.txt`，复制 `.env.example` 为 `.env`，然后用 `.venv/bin/python restore_photo.py` 启动。

## 常用参数

| 参数 | 说明 |
| --- | --- |
| `--mode direct` / `--mode tiled` | 选择快速或分块模式 |
| `--grid 列x行` | 分块数量，默认 `2x2`，相邻分块重叠 30%；例如 `3x2` |
| `--size 1K` / `2K` / `4K` / `6K` / `8K` | 输出分辨率档位，默认 `2K`。默认输出长边依次为 1280、2560、3840、5120、7680 像素，并保持原图比例；例如 1440×1920 的照片在 2K 下输出为 1920×2560 |
| `--scale` | 按原图的指定倍数输出；`--size` 仍决定发送给模型的生成档位 |
| `--max-side` | 设置输出长边；与 `--scale` 同用时表示最大长边 |
| `--model` | 模型名称。默认读取 `.env` 中的 `GEMINI_MODEL`，系统环境变量优先于 `.env`，命令行优先于两者 |
| `--color-strength` | 0 到 1，默认 `0.95`。数值越大，越接近原图颜色 |
| `--remove-watermark` | 移除可见水印，默认将右下角 `0.68,0.88,1,1` 排除在颜色校正之外 |
| `--wm-box x0,y0,x1,y1` | 自定义水印区域，同时启用去水印。坐标为 0 到 1，按纠正方向后的照片计算；左上角是 `0,0`，右下角是 `1,1`。可重复使用以指定多个区域 |
| `--keep-watermark` | 保留水印，用于覆盖拖拽脚本的默认设置 |
| `--format png` / `jpg` | 输出格式，默认 `png` |
| `--save-closeup` | 另存一张不缩放的特写：竖图截取中上部，横图截取中心，不会自动识别人脸 |
| `-o` / `--output` | 指定输出文件夹 |
| `--workers` | 分块并发数，默认 4，可设为 1 到 8 |
| `--overwrite` | 覆盖同名成品，但仍保护输入原图 |

可选模型包括 `gemini-nano-banana-2.1`、`gemini-nano-banana-3`、`gemini-3.1-flash-image`、`gemini-3-pro-image` 和旧版 `gemini-2.5-flash-image`。旧版 `gemini-2.5-flash-image` 只生成约 1K 的图片。

透明图片会合成到白色背景上。保存成品时不保留原图的 EXIF 信息（包括拍摄位置）。Gemini 生成的图片仍包含 Google 的不可见 SynthID 标记。

## 常见问题

- **提示未设置 API 密钥**：确认 `.env` 与 `PhotoRestore.exe` 或 `restore_photo.py` 在同一个文件夹，文件名不是 `.env.txt`。
- **401、403 或提示密钥无效**：检查密钥是否填写完整、项目是否启用了结算，以及网络是否能访问 Gemini API。
- **余额不足或请求过于频繁**：到 [AI Studio 计费页面](https://aistudio.google.com/billing) 查看余额。临时限流、服务器故障和网络错误会自动重试，每次等待时间逐渐增加。若经常限流，可添加 `--workers 2`。
- **网络超时或下载依赖失败**：检查网络或代理。网络超时后重试，之前的请求仍可能已经被服务器处理并计费。
- **水印没有去干净或水印不在右下角**：用 `--wm-box` 指定实际位置。分块模式会在该区域使用干净的整图底图。
- **某个分块被弃用**：脚本发现分块与原图差异过大时，会使用整图底图填补该区域。
- **颜色不够接近原图**：尝试 `--color-strength 1`。如果想保留更多生成图的颜色，可以降低到 `0.7`–`0.9`。
- **4K、6K 或 8K 处理很慢或内存不足**：建议先用默认的 2K，并减少 `--workers`。
- **移动了源码版工具文件夹后无法运行**：重新运行 `setup_windows.bat`，脚本会重建本文件夹内的虚拟环境并保留 `.env`。打包后的 EXE 版可直接移动整个文件夹。
- **程序窗口没有出现**：确认程序所在文件夹可写，并检查 `ui.html` 是否与程序放在一起。打包版必须保留整个文件夹，包括 `_internal`。
- **关闭窗口后想重新打开**：直接关闭窗口即可，后台程序会在几秒内自动退出。如果关闭时仍在处理照片，程序会等当前任务完成并保存后再退出。
