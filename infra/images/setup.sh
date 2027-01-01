#!/usr/bin/env bash
# Gets what image generation runs on: ComfyUI, its Python packages and the image model, each at one
# exact version and checked before it is used. Into ~/.local/share/apex-images, nothing else, without
# sudo. Safe to run again: what is there and right is left alone, and a broken-off download goes on.
#
#   bash infra/images/setup.sh           # all of it: about 16.3 GB to download, 25 GB of room
#   bash infra/images/setup.sh --check   # only says whether all of it is there and right
set -Eeuo pipefail
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE  # set, they would point git at another repository
umask 022  # the service runs as a user of its own, which must be able to read this

COMFYUI=https://github.com/Comfy-Org/ComfyUI.git
TAG=v0.50.0
COMMIT=908b255d84823bcd8449ce149bdd1ef3706a6490
# The model files' place at one fixed version of it. models.txt has their SHA-256 sums, names and GB
MODELS=https://huggingface.co/Comfy-Org/z_image_turbo/resolve/d24c4cf2a0cd98a42f23467e27e3d76ee9438b8e/split_files
PACKAGES_GB=11  # unpacked, with room to unpack

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
home=${APEX_IMAGES_HOME:-$HOME/.local/share/apex-images}
python=${APEX_IMAGES_PYTHON:-/usr/bin/python3.12}
packages=$(sha256sum "$here/requirements.txt" | cut -c1-12)
code=comfyui-$TAG venv=venv-$packages

say() { printf '%s\n' "$*"; }
die() { printf 'images setup: %s\n' "$*" >&2; exit 1; }

code_right() {
    [[ $(git -C "$home/$code" rev-parse HEAD 2>/dev/null) == "$COMMIT" ]] \
        && [[ -z $(git -C "$home/$code" status --porcelain 2>/dev/null) ]]
}
# .done is written last: without it an install was broken off
packages_right() { [[ -f $home/$venv/.done && -x $home/$venv/bin/python ]]; }
file_right() { [[ -f $2 ]] && printf '%s  %s\n' "$1" "$2" | sha256sum --check --status; }

if [[ ${1:-} == --check ]]; then
    wrong=0
    code_right && [[ $(readlink "$home/comfyui") == "$code" ]] \
        && say "ok  ComfyUI $TAG" || { say "no  ComfyUI $TAG"; wrong=1; }
    packages_right && [[ $(readlink "$home/venv") == "$venv" ]] \
        && say "ok  its packages" || { say "no  its packages"; wrong=1; }
    while read -r sum name _; do
        file_right "$sum" "$home/models/$name" && say "ok  $name" || { say "no  $name"; wrong=1; }
    done < "$here/models.txt"
    exit "$wrong"
fi
[[ $# == 0 ]] || die "no such option: $1 (only --check)"
[[ $EUID != 0 || ${APEX_IMAGES_ALLOW_ROOT:-0} == 1 ]] || die "run it without sudo"
[[ $(uname -s)-$(uname -m) == Linux-x86_64 ]] || die "this is for 64-bit Linux (WSL)"
[[ $("$python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null) == 3.12 ]] \
    || die "it needs Python 3.12 ($python is not there or is another version)"
"$python" -c 'import ensurepip' 2>/dev/null || die "first run: sudo apt install python3.12-venv"
mkdir -p "$home/models"

need=0
{ code_right && packages_right; } || need=$PACKAGES_GB
while read -r _ name gb; do
    [[ -f $home/models/$name ]] && continue
    there=$(stat -c %s "$home/models/$name.part" 2>/dev/null || echo 0)
    need=$(( need + gb - there / 1000000000 ))
done < "$here/models.txt"
free=$(df --output=avail -B1000000000 "$home" | tail -1)
(( free >= need )) || die "what is still to come needs $need GB free, and $home has $free GB"

say "1/3 ComfyUI $TAG"
if ! code_right; then
    rm -rf "${home:?}/$code.new" "${home:?}/$code"
    git init -q "$home/$code.new"
    git -C "$home/$code.new" fetch -q --depth 1 "$COMFYUI" "refs/tags/$TAG"
    [[ $(git -C "$home/$code.new" rev-parse 'FETCH_HEAD^{commit}') == "$COMMIT" ]] \
        || die "ComfyUI's $TAG is not the version APEX was made for. Nothing was installed"
    git -C "$home/$code.new" -c advice.detachedHead=false checkout -q "$COMMIT"
    mv "$home/$code.new" "$home/$code"
fi
ln -sfn "$code" "$home/comfyui"

say "2/3 Its packages (4 GB)"
if ! packages_right; then
    rm -rf "${home:?}/$venv"
    "$python" -m venv "$home/$venv"
    # Only ready-made packages with a sum in requirements.txt: nothing is built, no code runs yet
    "$home/$venv/bin/python" -m pip install --disable-pip-version-check --no-cache-dir \
        --index-url https://pypi.org/simple --only-binary :all: --require-hashes \
        -r "$here/requirements.txt"
    # And they are all that this ComfyUI asks for
    "$home/$venv/bin/python" -m pip install --disable-pip-version-check --no-index --quiet --dry-run \
        -r "$home/$code/requirements.txt" || die "requirements.txt here lacks a package ComfyUI needs"
    touch "$home/$venv/.done"
fi
ln -sfn "$venv" "$home/venv"

say "3/3 The image model (12.2 GB)"
while read -r sum name _; do
    target=$home/models/$name
    file_right "$sum" "$target" && { say "    $name is there"; continue; }
    mkdir -p "$(dirname "$target")"
    if ! file_right "$sum" "$target.part"; then
        say "    $name"
        curl --fail --location --proto '=https' --retry 5 --continue-at - --progress-bar \
            --output "$target.part" "$MODELS/$name" \
            || die "$name did not arrive whole. Run this again to go on"
        file_right "$sum" "$target.part" || {
            rm -f "$target.part"
            die "$name is not the file APEX was made for, so it was deleted"
        }
    fi
    mv "$target.part" "$target"
done < "$here/models.txt"

say "Ready. The card, as PyTorch sees it:"
"$home/venv/bin/python" -c 'import torch; print(" ", torch.cuda.get_device_name(0))' \
    || die "PyTorch can't use the card. It needs NVIDIA driver 580 or newer (nvidia-smi shows yours)"
