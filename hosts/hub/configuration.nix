# The hub box on NixOS. Phase 1 of docs/nixos-migration.md: parity with what
# cloud-init.yml + ops/ give the Ubuntu box today, and nothing more. The deploy door,
# sops-nix, comin and the platform stacks arrive in Phase 2.
{
  config,
  lib,
  pkgs,
  modulesPath,
  ...
}:

let
  docker = config.virtualisation.docker.package;

  # Hetzner routes a /64 to the server but doesn't announce it, so IPv6 is configured
  # statically. Filled in during Phase 3 from the Primary IP Terraform creates, which
  # outlives any one server. null means IPv4 only.
  ipv6Address = null; # e.g. "2a01:4f8:c0c:1234::1/64"

  # Targeted prunes, not `docker system prune`: that also removes unused networks, and
  # `edge` is `external` in every stack, so losing it while a stack is down strands it.
  docker-prune = pkgs.writeShellApplication {
    name = "docker-prune";
    runtimeInputs = [ docker ];
    text = ''
      docker container prune -f
      docker image prune -af
      docker builder prune -af --filter until=168h
      docker system df
    '';
  };
in
{
  imports = [
    (modulesPath + "/profiles/qemu-guest.nix")
    ./disko.nix
  ];

  nixpkgs.hostPlatform = "x86_64-linux";

  # The release this box was first installed with. It pins on-disk formats of stateful
  # services, not the package versions: never change it, not even on a release upgrade.
  system.stateVersion = "26.05";

  # ------------------------------------------------------------------ boot and network

  boot.loader.grub = {
    # disko adds every disk with an EF02 partition to GRUB's devices itself.
    efiSupport = true;
    efiInstallAsRemovable = true;
    # Each generation keeps a kernel in /boot; bound it so a 512M ESP never fills.
    configurationLimit = 10;
  };
  boot.initrd.availableKernelModules = [
    "ahci"
    "xhci_pci"
    "virtio_pci"
    "virtio_scsi"
    "sd_mod"
    "sr_mod"
  ];

  networking.hostName = "hub";
  networking.useNetworkd = true;
  networking.useDHCP = false; # the one interface is configured explicitly below
  services.resolved.enable = true;
  systemd.network.networks."10-wan" = {
    matchConfig.Name = "en*";
    networkConfig.DHCP = "ipv4";
    address = lib.optional (ipv6Address != null) ipv6Address;
    routes = lib.optional (ipv6Address != null) { Gateway = "fe80::1"; };
  };

  # Hetzner's cloud firewall (terraform/server.tf) is the real gate; this is a second.
  # Docker publishes Traefik's ports through its own iptables rules either way.
  networking.firewall.allowedTCPPorts = [
    80
    443
  ];

  time.timeZone = "UTC";

  # ----------------------------------------------------------------------- access

  # Every user is declared here; nothing can be added by hand and survive a switch.
  # root has no password, so there's no console login: recovery is Hetzner's rescue
  # system, or a rebuild.
  users.mutableUsers = false;
  users.users.root.openssh.authorizedKeys.keyFiles = [ ./keys/admin.pub ];

  services.openssh = {
    enable = true;
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "prohibit-password";
    };
  };

  services.fail2ban = {
    enable = true;
    maxretry = 5;
    bantime = "1h";
    jails.sshd.settings.findtime = "10m";
  };

  # App data under /srv/<app>/data is owned by uid/gid 1000, because that's what the
  # containers run as (life sets `user: "1000:1000"`). This account only
  # reserves the id and gives `ls -l` a name; nobody logs in as it, and it is not in
  # the docker group. Nothing but root is.
  users.groups.apps.gid = 1000;
  users.users.apps = {
    uid = 1000;
    group = "apps";
    isSystemUser = true;
    description = "Owner of /srv/<app>/data";
  };

  # --------------------------------------------------------------------- docker

  virtualisation.docker = {
    enable = true;
    daemon.settings = {
      # json-file's default grows unbounded and eventually fills the disk.
      log-driver = "json-file";
      log-opts = {
        max-size = "10m";
        max-file = "3";
      };
      live-restore = true;
    };
  };

  # The shared networks every stack declares as `external`. socket-proxy is
  # --internal: no route out, and only containers explicitly attached (Traefik,
  # Dozzle) can reach the filtered Docker API on it.
  systemd.services.docker-networks = {
    description = "Create the shared Docker networks";
    requires = [ "docker.service" ];
    after = [ "docker.service" ];
    wantedBy = [ "multi-user.target" ];
    path = [ docker ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      docker network inspect edge >/dev/null 2>&1 || docker network create edge
      docker network inspect socket-proxy >/dev/null 2>&1 || docker network create --internal socket-proxy
    '';
  };

  systemd.tmpfiles.rules = [
    "d /srv 0755 root root -"
    "d /srv/platform 0755 root root -"
  ];

  # ---------------------------------------------------------------- housekeeping

  # Nightly restic backup of every /srv/*/data, plus a pg_dumpall of any running
  # Postgres first. Same script the Ubuntu box runs; it reads its credentials from
  # /srv/platform/backup/.env until sops-nix takes that over in Phase 2.
  systemd.services.backup = {
    description = "Nightly restic backup of /srv/*/data to Spaces";
    requires = [ "docker.service" ];
    after = [ "docker.service" ];
    path = [
      pkgs.restic
      docker
    ];
    environment.HOME = "/root";
    serviceConfig.Type = "oneshot";
    script = builtins.readFile ../../stacks/backup/run.sh;
  };
  systemd.timers.backup = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 03:00:00";
      Persistent = true;
      RandomizedDelaySec = "30m";
    };
  };

  # Not `docker-prune`: NixOS's docker module already owns that unit name, for the
  # `autoPrune` option deliberately left off above.
  systemd.services.docker-cleanup = {
    description = "Reclaim disk from unused Docker images, containers and cache";
    requires = [ "docker.service" ];
    after = [ "docker.service" ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = lib.getExe docker-prune;
    };
  };
  systemd.timers.docker-cleanup = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "Sun 04:00";
      # A run missed because the box was rebooting must not mean waiting a week.
      Persistent = true;
      RandomizedDelaySec = "30m";
    };
  };

  # journald defaults to 10% of the disk; cap it well below that.
  services.journald.extraConfig = ''
    SystemMaxUse=500M
    MaxRetentionSec=1month
  '';

  nix.settings.experimental-features = [
    "nix-command"
    "flakes"
  ];
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 30d";
  };
  nix.optimise.automatic = true;

  # restic for hand restores (docs/disaster-recovery.md), rsync for the cutover copy.
  environment.systemPackages = [
    docker-prune
    pkgs.restic
    pkgs.rsync
  ];
}
