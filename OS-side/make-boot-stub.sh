#!/usr/bin/env bash
# Builds PendriveLinux-boot.iso: a tiny (a few MB) BIOS+UEFI boot ISO whose only job is to
# start the PendriveLinux OS that UUI-Py installed on the same USB drive (the ext4 partition
# labeled PLX-ROOT after Ventoy's partitions).
#
# UUI-Py copies it to <drive>/UUI/ so Ventoy lists it as an ordinary item in its MAIN menu -
# that is what lets "start the OS automatically" use Ventoy's normal countdown: any key stops
# it and the usual menu (with every other ISO) is right there.
#
# Run this on Linux:  sudo apt install grub-common grub-pc-bin grub-efi-amd64-bin xorriso mtools
#                     ./make-boot-stub.sh [output.iso]
# Then put the ISO in UUI4Linux/UUIFILES/ (shared by the Linux and Windows builds).
set -euo pipefail

OUT="${1:-PendriveLinux-boot.iso}"
for t in grub-mkrescue xorriso mformat; do
    command -v "$t" >/dev/null 2>&1 || {
        echo "Missing $t - install: grub-common grub-pc-bin grub-efi-amd64-bin xorriso mtools" >&2
        exit 1
    }
done

W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
mkdir -p "$W/iso/boot/grub"

cat > "$W/iso/boot/grub/grub.cfg" <<'EOF'
set timeout=0
set default=0
insmod part_msdos
insmod part_gpt
insmod ext2

menuentry "PendriveLinux" {
    search --no-floppy --label PLX-ROOT --set=root
    linux /vmlinuz root=LABEL=PLX-ROOT rw rootwait quiet plx.ventoy=1
    initrd /initrd.img
}
menuentry "PendriveLinux - safe graphics" {
    search --no-floppy --label PLX-ROOT --set=root
    linux /vmlinuz root=LABEL=PLX-ROOT rw rootwait nomodeset plx.ventoy=1
    initrd /initrd.img
}
EOF

grub-mkrescue -o "$OUT" "$W/iso" --modules="part_msdos part_gpt ext2 search_label normal linux"
ls -l "$OUT"
echo "Done. Upload $OUT to https://pendrivelinux.com/downloads/ (the file name must stay PendriveLinux-boot.iso)."
