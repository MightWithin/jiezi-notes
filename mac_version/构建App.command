#!/bin/bash
# 双击运行：构建需要同目录脚本的「芥子听课」（芥子听课.app，就放在这个文件夹里）。
# 源码更新后重新运行即可。过程写在「构建日志.txt」里。
cd -- "$(dirname -- "$0")" || exit 1
LOG="构建日志.txt"
: > "$LOG"
say() { echo "$@" | tee -a "$LOG"; }
# NOTES_BUILD_QUIET=1：由别的脚本调用——结束时不等回车，也不自动打开 App。
finish() { echo; [ -z "$NOTES_BUILD_QUIET" ] && read -r -p "按回车关闭窗口……"; exit "$1"; }

say "===== 构建芥子听课.app  $(date '+%Y-%m-%d %H:%M:%S') ====="
say "系统：$(sw_vers -productVersion 2>/dev/null)  $(uname -m)"
# 优先使用已选择的工具链及 SDK；兼容完整 Xcode 和独立命令行工具。
DEV_DIR="$(xcode-select -p 2>/dev/null)"
SWIFTC="$(command -v swiftc)"; SDK_ARGS=()
if [ -x "$DEV_DIR/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc" ]; then
  SWIFTC="$DEV_DIR/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc"
  [ -d "$DEV_DIR/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk" ] && SDK_ARGS=(-sdk "$DEV_DIR/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk")
fi
LIPO_BIN="$(command -v lipo)"
[ -x "$DEV_DIR/Toolchains/XcodeDefault.xctoolchain/usr/bin/lipo" ] && LIPO_BIN="$DEV_DIR/Toolchains/XcodeDefault.xctoolchain/usr/bin/lipo"


# 1. 找一个装好 opencv 的 Python，连同 PATH 一起记下来给 App 用
SHELL_PATH="$(/bin/zsh -lic 'printf "%s" "$PATH"' 2>/dev/null | tail -n 1)"
[ -n "$SHELL_PATH" ] && export PATH="$SHELL_PATH:$PATH"
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
PYBIN=""
# 上次构建记下的 Python 排在最前面：它还能用、还装着 opencv 就继续用它，免得重新构建后换成另一个没装组件的 Python
PREV_PY="$(sed -n 's/.*"python": *"\([^"]*\)".*/\1/p' 启动环境.json 2>/dev/null | head -n 1)"
for c in "$PREV_PY" "$(/bin/zsh -lic 'python3 -c "import sys; print(sys.executable)"' 2>/dev/null | tail -n 1)" "$(command -v python3)" \
         /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  [ -n "$c" ] && [ -x "$c" ] || continue
  if "$c" -c 'import cv2, numpy' >/dev/null 2>&1; then PYBIN="$c"; break; fi
done
# 没有装好 opencv 的 Python 时，用第一个能运行的 Python 3.9 及以上版本：缺少的组件可在 App 的“设置 → 依赖组件”中安装
if [ -z "$PYBIN" ]; then
  for c in "$(command -v python3)" /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    [ -n "$c" ] && [ -x "$c" ] || continue
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then PYBIN="$c"; NEED_COMPONENTS=1; break; fi
  done
fi
if [ -z "$PYBIN" ]; then
  say "未找到可用的 Python 3（需 3.9 或更新版本）。请先在终端运行：xcode-select --install"
  finish 1
fi
say "Python：$PYBIN"
[ -n "$NEED_COMPONENTS" ] && say "注意：此 Python 尚未安装 opencv-python。打开 App 后，请在“设置 → 依赖组件”中安装“板书与幻灯片识别”。"
command -v ffmpeg >/dev/null 2>&1 || say "注意：未找到 ffmpeg。打开 App 后，可在“设置 → 依赖组件”中安装“视频处理”，或自行运行 brew install ffmpeg。"
if ! "$PYBIN" - "$PYBIN" "$PATH" <<'PY' 2>>"$LOG"
import json, sys
json.dump(dict(python=sys.argv[1], path=sys.argv[2]), open("启动环境.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
PY
then say "无法写入 启动环境.json。"; finish 1; fi

# 2. 编译
VERSION="$(cat VERSION)"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { say "VERSION 应为三段数字版本号。"; finish 1; }
BUILDNO="$(date -u '+%Y%m%d%H%M%S')"
if ! command -v swiftc >/dev/null 2>&1; then
  say "未找到 Swift 编译器。请先在终端运行：xcode-select --install"
  finish 1
fi
say "Swift：$("$SWIFTC" --version 2>&1 | head -n 1)"
BUILD="$(mktemp -d)"; APP="$BUILD/芥子听课.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>芥子听课</string>
  <key>CFBundleDisplayName</key><string>芥子听课</string>
  <key>CFBundleIdentifier</key><string>local.coursenotes.app</string>
  <key>CFBundleExecutable</key><string>CourseNotes</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>CFBundleVersion</key><string>$BUILDNO</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict></plist>
PLIST
say "正在编译（约一分钟）……"
if ! "$SWIFTC" "${SDK_ARGS[@]}" -swift-version 5 -O -target "$(uname -m)-apple-macos14.0" -framework Cocoa -framework WebKit -framework SwiftUI \
     -o "$APP/Contents/MacOS/CourseNotes" 原生App/main.swift 原生App/Store.swift 原生App/Views.swift 原生App/TeachingLogin.swift >>"$LOG" 2>&1; then
  say "编译未成功。原因记录在「构建日志.txt」中。"
  tail -n 30 "$LOG"
  rm -rf "$BUILD"
  finish 1
fi
[ -f "原生App/AppIcon.icns" ] && cp "原生App/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
cp ../LICENSE "$APP/Contents/Resources/LICENSE" || finish 1
cp 原生App/图标/icon_*.png "$APP/Contents/Resources/" 2>/dev/null      # 各主题色的图标：App 里换主题时图标跟着换
codesign --force --sign - "$APP" >>"$LOG" 2>&1 || say "注意：签名未成功（一般不影响使用）。"

# 3. 放到工具文件夹里（旧的换掉），然后打开
# 首次改名时也归档原来的 App，避免出现两个入口。只检查此目录，不关闭正在运行的应用。
# 旧版本仅备份到当前目录。
PREVIOUS_APP="$("$PYBIN" -B -c 'import app_paths; print(app_paths.PREVIOUS_NAME + ".app")')" || finish 1
for existing in "芥子听课.app" "$PREVIOUS_APP"; do
  [ -d "$existing" ] || continue
  if [ "$(plutil -extract CFBundleIdentifier raw "$existing/Contents/Info.plist" 2>/dev/null)" != "local.coursenotes.app" ]; then
    say "同名应用不属于本项目，已停止构建。"; finish 1
  fi
  if /usr/sbin/lsof -nP -t -- "$PWD/$existing/Contents/MacOS/CourseNotes" >/dev/null 2>&1; then
    say "当前目录的应用正在运行。请先退出应用再构建。"; finish 1
  fi
done
for existing in "芥子听课.app" "$PREVIOUS_APP"; do
  [ -d "$existing" ] || continue
  OLD_DIR="备份/构建前的App"
  mkdir -p "$OLD_DIR" || finish 1
  mv "$existing" "$OLD_DIR/${existing%.app}_$(date '+%Y%m%d_%H%M%S')_$(basename "$(pwd)").app" || finish 1
  ls -1d "$OLD_DIR"/芥子听课_*.app 2>/dev/null | sort -r | tail -n +4 | while IFS= read -r old; do rm -rf "$old"; done
done
if ! mv "$APP" "芥子听课.app"; then say "无法放入此文件夹。"; rm -rf "$BUILD"; finish 1; fi
rm -rf "$BUILD"
say "构建成功：$(pwd)/芥子听课.app"
say "此后直接双击「芥子听课.app」即可（可拖入程序坞；请勿将其移出此文件夹）。"
[ -z "$NOTES_BUILD_QUIET" ] && open "芥子听课.app"
finish 0
