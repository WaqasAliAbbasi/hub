# The platform stacks: each stacks/<name>/compose.yml, run by a `stack-<name>` unit.
# compose is the source of truth and the unit only runs `up -d`; secrets come from
# /run/secrets (sops-nix) rather than a decrypted file in the stack directory.
{
  config,
  lib,
  pkgs,
  ...
}:

let
  docker = config.virtualisation.docker.package;

  # Traefik's file provider directory: this repo's stacks/traefik/dynamic/*.yml,
  # copied in as platform-*.yml, and the app-<app>.yml routes hub-deploy writes
  # (door/default.nix, routesDir). Traefik watches only one directory, and only its
  # top level, so both live here.
  dynamicDir = "/var/lib/traefik-dynamic";

  # Copies in the platform's files, each under a name Traefik skips (not .yml)
  # first, so it never reads half of one; then drops platform files that are gone.
  # App files are hub-deploy's and left alone.
  installDynamic = pkgs.writeShellScript "traefik-dynamic" ''
    set -euo pipefail
    PATH=${lib.makeBinPath [ pkgs.coreutils ]}
    src=${stackSource "traefik"}/dynamic
    install -d -m 0755 ${dynamicDir}
    for f in "$src"/*.yml; do
      name=platform-$(basename "$f")
      install -m 0644 "$f" "${dynamicDir}/$name.new"
      mv -f "${dynamicDir}/$name.new" "${dynamicDir}/$name"
    done
    for f in ${dynamicDir}/platform-*.yml; do
      [ -e "$f" ] || continue
      name=$(basename "$f")
      [ -e "$src/''${name#platform-}" ] || rm -f "$f"
    done
  '';

  # Traefik on every app's edge network (created in door/default.nix), on top of
  # stacks/traefik/compose.yml. Generated from apps.nix, so registering an app attaches
  # Traefik to its network: the reload recreates Traefik onto it.
  traefikAppNetworks =
    let
      networks = map (name: "edge-${name}") (lib.attrNames (import ./apps.nix));
    in
    pkgs.writeText "traefik-app-networks.json" (
      builtins.toJSON {
        services.traefik.networks = lib.genAttrs networks (_: { });
        networks = lib.genAttrs networks (_: {
          external = true;
        });
      }
    );

  # environment is what the unit passes to compose; prepare runs before every
  # `up -d`, start and reload; extraFiles are compose files layered over the stack's.
  stacks = {
    traefik = {
      environment = {
        ADMIN_USERS_FILE = config.sops.secrets.traefik_admin_users.path;
        DYNAMIC_DIR = dynamicDir;
      };
      prepare = installDynamic;
      extraFiles = [ traefikAppNetworks ];
    };
    dozzle = { };
  };

  # The stack as compose reads it, in the Nix store. The store is world-readable, so
  # ciphertext and templates stay out; secrets come from /run/secrets instead.
  stackSource =
    name:
    builtins.path {
      name = "stack-${name}";
      path = ../../stacks + "/${name}";
      filter =
        path: _type:
        !(lib.hasSuffix ".enc" path || lib.hasSuffix ".enc.env" path || lib.hasSuffix ".example" path);
    };

  stackUnit =
    name: stack:
    let
      compose = lib.concatStringsSep " " (
        [
          "${lib.getExe docker} compose -f ${stackSource name}/compose.yml"
        ]
        ++ map (f: "-f ${f}") (stack.extraFiles or [ ])
      );
      up = "${compose} up -d --remove-orphans --wait --wait-timeout 120";
    in
    {
      description = "Platform stack ${name} (stacks/${name}/compose.yml)";
      # wants, not requires: a Docker restart (an upgrade, say) mustn't stop the unit and
      # take its containers down; live-restore keeps them running through it.
      wants = [ "docker.service" ];
      requires = [ "docker-networks.service" ];
      # Secrets need no ordering: sops-nix installs them during activation, before
      # any unit starts.
      after = [
        "docker.service"
        "docker-networks.service"
      ];
      wantedBy = [ "multi-user.target" ];
      environment = stack.environment or { };
      # A changed stack is reloaded, not restarted: `up -d` recreates only the services
      # whose config changed, so a Dozzle bump doesn't bounce Traefik.
      reloadIfChanged = true;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = up;
        ExecReload = lib.optional (stack ? prepare) stack.prepare ++ [ up ];
        # Runs when the stack is removed from `stacks` above (and at shutdown).
        ExecStop = "${compose} down";
        TimeoutStartSec = "5min";
      }
      // lib.optionalAttrs (stack ? prepare) { ExecStartPre = stack.prepare; };
    };
in
{
  systemd.services = lib.mapAttrs' (
    name: stack: lib.nameValuePair "stack-${name}" (stackUnit name stack)
  ) stacks;

  # Before any unit: hub-deploy writes into it too.
  systemd.tmpfiles.rules = [ "d ${dynamicDir} 0755 root root -" ];

  # Bind-mounted into Traefik. Docker resolves the /run/secrets symlink when the
  # container is created, so a changed file needs the container recreated: a restart
  # (down, up), not a reload.
  sops.secrets.traefik_admin_users = {
    sopsFile = ../../stacks/traefik/admin-users.enc;
    format = "binary";
    restartUnits = [ "stack-traefik.service" ];
  };
}
