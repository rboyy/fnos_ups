#!/usr/bin/env bash
# 构建指定架构的飞牛 fnOS 应用包（.fpk）。
# 用法: scripts/build_fpk.sh <x86|arm|all> [输出目录，默认 dist]
set -euo pipefail

PLATFORM="${1:-}"
case "$PLATFORM" in
    x86|arm|all) ;;
    *)
        echo "用法: $0 <x86|arm|all> [输出目录]" >&2
        exit 2
        ;;
esac

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${2:-$ROOT/dist}"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"

manifest_field() {
    sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$ROOT/manifest" |
        head -n 1 | tr -d '\r' | sed 's/[[:space:]]*$//'
}

APPNAME="$(manifest_field appname)"
VERSION="$(manifest_field version)"
if [[ -z "$APPNAME" || -z "$VERSION" ]]; then
    echo "manifest 缺少 appname 或 version" >&2
    exit 1
fi

for required in app/bin/main.py app/bin/watchdog.py app/bin/configuration.py \
    app/ui/config app/www/index.html ICON.PNG ICON_256.PNG \
    cmd/main config/privilege config/resource wizard/install; do
    if [[ ! -e "$ROOT/$required" ]]; then
        echo "缺少打包所需文件：$required" >&2
        exit 1
    fi
done

WORK="$(mktemp -d "${TMPDIR:-/tmp}/fnos-fpk.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
STAGE="$WORK/stage"
mkdir -p "$STAGE"

# 运行时只带 bin、ui、www，排除 Python 缓存
tar -czf "$STAGE/app.tgz" -C "$ROOT/app" \
    --exclude='__pycache__' --exclude='*.py[co]' bin ui www

# 包内 manifest 写入目标架构，仓库里的 manifest 保持原样
sed "s/^platform[[:space:]]*=.*/platform              = $PLATFORM/" \
    "$ROOT/manifest" > "$STAGE/manifest"
if ! grep -Eq "^platform[[:space:]]*=[[:space:]]*${PLATFORM}[[:space:]]*$" "$STAGE/manifest"; then
    echo "写入 platform=$PLATFORM 失败，请检查 manifest" >&2
    exit 1
fi

cp "$ROOT/ICON.PNG" "$ROOT/ICON_256.PNG" "$STAGE/"
cp -R "$ROOT/cmd" "$ROOT/config" "$ROOT/wizard" "$STAGE/"
find "$STAGE" \( -name '.DS_Store' -o -name '._*' -o -name '__pycache__' \) -exec rm -rf {} +

OUT="$OUT_DIR/${APPNAME}-${VERSION}-${PLATFORM}.fpk"
rm -f "$OUT"
tar -czf "$OUT" -C "$STAGE" .

# 自检：解包后确认架构、版本、运行时代码和可执行权限
CHECK="$WORK/check"
mkdir -p "$CHECK"
tar -xzf "$OUT" -C "$CHECK"
grep -Eq "^platform[[:space:]]*=[[:space:]]*${PLATFORM}[[:space:]]*$" "$CHECK/manifest"
grep -Eq "^version[[:space:]]*=[[:space:]]*${VERSION}[[:space:]]*$" "$CHECK/manifest"
[[ -x "$CHECK/cmd/main" ]]
for required in manifest app.tgz ICON.PNG ICON_256.PNG config/privilege config/resource wizard/install; do
    [[ -f "$CHECK/$required" ]] || { echo "自检失败：包内缺少 $required" >&2; exit 1; }
done
tar -tzf "$CHECK/app.tgz" > "$WORK/app-list.txt"
for required in bin/main.py bin/watchdog.py bin/configuration.py ui/config www/index.html www/js/app.js; do
    grep -Eq "^(\./)?${required}$" "$WORK/app-list.txt" ||
        { echo "自检失败：app.tgz 缺少 $required" >&2; exit 1; }
done
if grep -Eq '(__pycache__|\.py[co]$)' "$WORK/app-list.txt"; then
    echo "自检失败：app.tgz 含 Python 缓存" >&2
    exit 1
fi

echo "OK  $OUT  platform=$PLATFORM  version=$VERSION  size=$(wc -c < "$OUT" | tr -d ' ')B"
if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$OUT"
else
    shasum -a 256 "$OUT"
fi
