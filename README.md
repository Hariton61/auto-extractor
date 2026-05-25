# Auto Extractor

自动识别、批量解压、修正后缀 — macOS 桌面解压工具。

通过读取文件头 magic number 判断真实类型（不依赖后缀），调用 7-Zip 解压，
支持递归解压、密码池、自动后缀修正。

## 安装

```bash
pip install -r requirements.txt
```

## 启动

### GUI（推荐）

```bash
python auto_extract_gui.py
```

或直接双击 `auto_extract_gui.py`。

### 命令行

```bash
python auto_extract.py <input_dir> <output_dir> [options]
```

示例：

```bash
python auto_extract.py ~/Downloads/archives ~/Desktop/output --recursive --password mypass
```

### 使用步骤

1. 选择输入文件夹（包含压缩包）
2. 选择输出文件夹（解压结果存放位置）
3. 输入密码（可留空，解压时按需提示）
4. 确认解压组件状态为"已就绪"
5. 勾选所需选项（递归解压、后缀修正等）
6. 点击"开始解压"

## 解压组件

App 优先使用以下来源的 7zz / 7z：

1. **内置 7zz**：`resources/bin/7zz`（打包后位于 `.app/Contents/Resources/bin/7zz`）
2. **系统安装**：`/opt/homebrew/bin/7z`（`brew install p7zip`）

如果都没有，可通过 GUI 中的"更改..."按钮手动指定。

通常不需要额外安装 7-Zip。

## 支持的文件类型

### 压缩包
zip, 7z, rar (RAR4/RAR5), gzip, bzip2, xz

### 媒体/文档
mp4, mov, m4a, mkv/webm, avi, mp3, wav, flac, ogg, jpg, png, gif, webp, bmp, pdf

### 安全策略
- 不执行 `.exe`，只通过签名扫描 + `7z t` 检测是否为自解压包
- 未知文件保持原样
- 密码不写入日志或磁盘
- `.docx`/`.xlsx`/`.pptx` 等 ZIP 容器不会被误改后缀

## 命令行参数

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `input_dir` | 要扫描的目录 | 必选 |
| `output_dir` | 输出根目录 | 必选 |
| `--7z PATH` | 7z 可执行文件路径 | 自动查找 |
| `--password PWD` | 初始密码 | 无 |
| `--recursive` | 递归解压 | 关闭 |
| `--max-depth N` | 最大递归深度 | 3 |
| `--fix-extensions` | 自动修正后缀 | 开启 |
| `--no-fix-extensions` | 禁用后缀修正 | — |
| `--dry-run` | 只扫描不出力 | — |
| `--verbose` | 详细输出 | — |

## 打包为 macOS App

```bash
# 1. 准备内置 7zz
mkdir -p resources/bin
cp /path/to/7zz resources/bin/7zz
chmod +x resources/bin/7zz

# 2. 使用 PyInstaller 打包
pip install pyinstaller
pyinstaller --windowed --name "Auto Extractor" \
  --add-data "resources/bin/7zz:Resources/bin/7zz" \
  auto_extract_gui.py

# 3. 输出在 dist/Auto Extractor.app
```

### 代码签名（可选）

分发给他人时通常需要签名和公证：

```bash
codesign --deep --force --verify --verbose --sign "Developer ID Application: ..." dist/Auto Extractor.app
xcrun notarytool submit dist/Auto\ Extractor.app --apple-id ... --team-id ... --wait
```

自用可以不签名。

## 已知限制

- 需要 macOS 10.15+ (Qt 6 要求)
- 解压大型压缩包时 GUI 进度条精度有限（基于 CLI 输出解析）
- 密码通过命令行参数传递，可能在 `ps` 中短暂可见（本地单用户环境风险较低）
- 7zz 需要可执行权限（`chmod +x`），打包时需注意

## 项目结构

```
auto_extract.py        — CLI 核心（解压、识别、递归清理）
app_adapter.py         — 7zz 路径适配层
auto_extract_gui.py    — PySide6 GUI
resources/bin/7zz      — 内置 7zz 二进制（打包时放入）
requirements.txt       — Python 依赖
```
