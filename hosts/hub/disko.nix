# Disk layout, applied by nixos-anywhere at install time. It wipes the disk: this only
# ever runs against a brand-new server.
#
# GPT with both a BIOS boot partition and an ESP, so GRUB boots whichever way Hetzner's
# firmware starts the VM. One ext4 root: everything stateful lives under /srv and is
# backed up by restic, so there's nothing to gain from a cleverer layout.
{ lib, ... }:
{
  disko.devices.disk.main = {
    device = lib.mkDefault "/dev/sda";
    type = "disk";
    content = {
      type = "gpt";
      partitions = {
        bios = {
          size = "1M";
          type = "EF02";
        };
        esp = {
          size = "512M";
          type = "EF00";
          content = {
            type = "filesystem";
            format = "vfat";
            mountpoint = "/boot";
            mountOptions = [ "umask=0077" ];
          };
        };
        root = {
          size = "100%";
          content = {
            type = "filesystem";
            format = "ext4";
            mountpoint = "/";
          };
        };
      };
    };
  };
}
