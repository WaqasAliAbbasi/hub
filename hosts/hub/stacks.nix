# The platform stacks: each stacks/<name>/compose.yml, run by a `stack-<name>` unit.
# The compose files are the same ones `make up` runs on the old box; only where their
# secrets come from differs (/run/secrets here, files `make sync` writes there).
{
  config,
  lib,
  ...
}:

let
  docker = config.virtualisation.docker.package;

  # environment is what the unit passes to compose.
  stacks = {
    traefik = {
      environment.ADMIN_USERS_FILE = config.sops.secrets.traefik_admin_users.path;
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
      compose = "${lib.getExe docker} compose -f ${stackSource name}/compose.yml";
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
        ExecReload = up;
        # Runs when the stack is removed from `stacks` above (and at shutdown).
        ExecStop = "${compose} down";
        TimeoutStartSec = "5min";
      };
    };
in
{
  systemd.services = lib.mapAttrs' (
    name: stack: lib.nameValuePair "stack-${name}" (stackUnit name stack)
  ) stacks;

  # Bind-mounted into Traefik. Docker resolves the /run/secrets symlink when the
  # container is created, so a changed file needs the container recreated: a restart
  # (down, up), not a reload.
  sops.secrets.traefik_admin_users = {
    sopsFile = ../../stacks/traefik/admin-users.enc;
    format = "binary";
    restartUnits = [ "stack-traefik.service" ];
  };
}
