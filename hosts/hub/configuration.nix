# The hub box on NixOS (docs/design.md). Declares the OS that comin keeps
# applied from this repo: users, sshd, Docker, the platform stacks, the deploy door,
# backups, and comin itself.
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
  ipv6Address = "2a01:4f8:c015:1d73::1/64"; # the Primary IP hub-v6 (terraform/server.tf)

  # Targeted prunes, not `docker system prune`: that also removes unused networks, and
  # the platform's and apps' networks are `external` in every stack, so losing one
  # while a stack is down strands it.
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


  # The backup and its retention: stacks/backup/run.sh in one mode or the other.
  backupUnit = mode: description: {
    inherit description;
    requires = [ "docker.service" ];
    after = [
      "docker.service"
      "hub-restore.service"
    ];
    unitConfig.ConditionPathExists = "/srv/.restored";
    path = [
      pkgs.restic
      docker
      pkgs.sqlite # VACUUM INTO: each SQLite database's consistent copy
      pkgs.util-linux # setpriv: copying it as its owner
    ];
    environment = {
      HOME = "/root";
      BACKUP_ENV_FILE = config.sops.secrets.backup_env.path;
    };
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.writeShellScript "hub-backup" (builtins.readFile ../../stacks/backup/run.sh)} ${mode}";
    };
  };
in
{
  imports = [
    (modulesPath + "/profiles/qemu-guest.nix")
    ./disko.nix
    ./stacks.nix
    ./door
    ./comin.nix
  ];

  nixpkgs.hostPlatform = "x86_64-linux";

  # The release this box was first installed with. It pins on-disk formats of stateful
  # services, not the package versions: never change it, not even on a release upgrade.
  system.stateVersion = "26.11";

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
  services.resolved = {
    enable = true;
    # Both default on, listening on every interface (the Docker bridges included) for
    # local-network name lookups a lone cloud server never makes.
    settings.Resolve = {
      LLMNR = false;
      MulticastDNS = false;
    };
  };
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

  # The box routes for Docker, so it's a router to the kernel: it would take ICMP
  # redirects rewriting its routes, and send them. It has one uplink and nothing to
  # redirect anyone to.
  boot.kernel.sysctl = {
    "net.ipv4.conf.all.accept_redirects" = 0;
    "net.ipv4.conf.default.accept_redirects" = 0;
    "net.ipv4.conf.all.send_redirects" = 0;
    "net.ipv4.conf.default.send_redirects" = 0;
    "net.ipv6.conf.all.accept_redirects" = 0;
    "net.ipv6.conf.default.accept_redirects" = 0;
  };

  # /tmp is on the root disk; start each boot with it empty.
  boot.tmp.cleanOnBoot = true;

  time.timeZone = "UTC";

  # ----------------------------------------------------------------------- access

  # Every user is declared here; nothing can be added by hand and survive a switch.
  # root has no password, so there's no console login: recovery is Hetzner's rescue
  # system, or a rebuild.
  users.mutableUsers = false;
  users.users.root.openssh.authorizedKeys.keyFiles = [ ./keys/admin.pub ];

  services.openssh = {
    enable = true;
    # One host key: the ed25519 one pre-generated in this repo and installed by
    # nixos-anywhere, which sops-nix also decrypts with. No RSA key to go unpinned.
    hostKeys = [
      {
        type = "ed25519";
        path = "/etc/ssh/ssh_host_ed25519_key";
      }
    ];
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

  # Container data keeps its numeric owner on the host (FreshRSS's is 33, Postgres's
  # 999), and NixOS hands out unpinned system ids from 999 down. So every account
  # gets a fixed id, and none of them may be one that container data uses: otherwise
  # a host service account could read StudentBase's database files.
  users.users.sshd.uid = 160;
  users.groups.sshd.gid = 160;
  users.users.nscd.uid = 161;
  users.groups.nscd.gid = 161;
  users.users.systemd-oom.uid = 162;
  users.groups.systemd-oom.gid = 162;
  users.groups.systemd-coredump.gid = 163;
  users.groups.fail2ban.gid = 164; # new in 26.11
  assertions =
    let
      reserved = [
        33
        999
      ];
      check =
        kind: attrs: idOf:
        lib.mapAttrsToList (name: v: {
          assertion = idOf v != null && !(lib.elem (idOf v) reserved);
          message = "${kind} ${name} needs a pinned id that isn't ${toString reserved} (container data), got ${toString (idOf v)}";
        }) attrs;
    in
    check "user" config.users.users (u: u.uid) ++ check "group" config.users.groups (g: g.gid);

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

  # The platform networks the stacks declare as `external` (each app's edge-<app> is
  # added in door/default.nix). `edge` is Traefik's way in and out: its published ports
  # and ACME need a network that isn't --internal. socket-proxy and admin are
  # --internal, and only containers explicitly attached can reach anything on them:
  # the filtered Docker API (Traefik, Dozzle), and Dozzle (Traefik), which reads
  # every container's logs and must sit where no app can reach it.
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
      docker network inspect admin >/dev/null 2>&1 || docker network create --internal admin
    '';
  };

  systemd.tmpfiles.rules = [
    "d /srv 0755 root root -"
    "d /srv/platform 0755 root root -"
    # backup's working directory: pg-dumps/ and last-success.
    "d /srv/platform/backup 0700 root root -"
  ];

  # -------------------------------------------------------------------- secrets

  # Decrypted at activation with the box's SSH host key (as age, via ssh-to-age) into
  # /run/secrets, which is in memory (ramfs, so not even swap): plaintext never reaches
  # the disk. Which files the box can
  # decrypt at all is set by .sops.yaml; terraform's tokens aren't among them.
  sops = {
    age.sshKeyPaths = [ "/etc/ssh/ssh_host_ed25519_key" ];
    gnupg.sshKeyPaths = [ ]; # age only
    defaultSopsFile = ./secrets.enc.yaml;

    secrets = {
      # The permanent age key every app's secrets are encrypted to. Only hub-deploy,
      # running as root, reads it.
      hub_age_key = { };

      backup_env = {
        sopsFile = ../../stacks/backup/secrets.enc.env;
        format = "dotenv";
        key = ""; # the whole file
      };
    };
  };

  # ---------------------------------------------------------------- housekeeping

  # Hourly restic backup of every /srv/*/data and /srv/*/.release, with consistent
  # copies of each database first (a pg_dumpall of any running Postgres, VACUUM INTO
  # of each SQLite file), and retention applied daily. Credentials come from sops-nix.
  #
  # Neither runs on a box that hasn't been restored yet (hub-restore, in door/): an
  # empty fresh box must never become the newest snapshot.
  systemd.services.backup = backupUnit "backup" "Hourly restic backup of /srv/*/data and /srv/*/.release to Spaces";
  systemd.services.backup-prune = backupUnit "prune" "Daily restic retention (forget --prune) on the backups in Spaces";
  systemd.timers.backup = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "hourly";
      Persistent = true;
      RandomizedDelaySec = "5m";
    };
  };
  systemd.timers.backup-prune = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 04:30:00";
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

  # comin switches to a new generation without rebooting, so a kernel fix only takes
  # effect at the next boot. Reboot at 05:00 HKT (21:00 UTC) when the booted kernel
  # differs from the current generation's; Docker's restart policies bring every app
  # back. It won't cut off an hourly backup.
  systemd.services.reboot-for-kernel = {
    description = "Reboot if the running kernel differs from the current generation's";
    path = [
      pkgs.coreutils
      config.systemd.package
    ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = pkgs.writeShellScript "reboot-for-kernel" ''
        current=$(readlink -f /run/current-system/kernel)
        booted=$(readlink -f /run/booted-system/kernel 2>/dev/null || echo "$current")
        if [ "$booted" = "$current" ]; then
          echo "kernel unchanged: $current"
          exit 0
        fi

        # The hourly backup can take a while; let it finish and try again next time.
        state=$(systemctl show -p ActiveState --value backup.service)
        if [ "$state" = "activating" ] || [ "$state" = "active" ]; then
          echo "backup is $state; leaving the reboot for the next run"
          exit 0
        fi

        echo "kernel changed: $booted -> $current; rebooting"
        systemctl reboot
      '';
    };
  };
  systemd.timers.reboot-for-kernel = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 21:00:00"; # 05:00 HKT; the box runs UTC
      Persistent = true;
      # Spread it so it doesn't deterministically race the top-of-the-hour backup.
      RandomizedDelaySec = "15m";
    };
  };

  # journald defaults to 10% of the disk; cap it well below that.
  services.journald.settings.Journal = {
    SystemMaxUse = "500M";
    MaxRetentionSec = "1month";
  };

  nix.settings.experimental-features = [
    "nix-command"
    "flakes"
  ];
  # Only root uses Nix here (comin runs as root). The app logins can only run their
  # forced command anyway; this keeps them off the daemon too.
  nix.settings.allowed-users = [ "root" ];
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 30d";
  };
  nix.optimise.automatic = true;

  # Nothing installed that isn't asked for: NixOS adds perl, rsync and strace by
  # default, and man pages for everything.
  environment.defaultPackages = [ ];
  documentation.enable = false;

  # restic for hand restores (docs/disaster-recovery.md), rsync for copying data by hand.
  environment.systemPackages = [
    docker-prune
    pkgs.restic
    pkgs.rsync
  ];
}
