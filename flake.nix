{
  description = "hub: the one box that hosts everything (see docs/nixos-migration.md)";

  inputs = {
    # Stable channel. Moving to the next one is the twice-yearly release upgrade: a
    # reviewed PR with the release notes read. Within a channel, Renovate refreshes
    # flake.lock weekly, which is how security fixes arrive.
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";

    # Declarative disk layout, used by nixos-anywhere at install time.
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # Decrypts this repo's sops files on the box at activation, with the box's SSH host
    # key, into /run/secrets (in memory).
    sops-nix = {
      url = "github:Mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # Pulls this repo's main and switches the box to it: how host changes deploy.
    comin = {
      url = "github:nlewo/comin";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    {
      nixpkgs,
      disko,
      sops-nix,
      comin,
      ...
    }:
    {
      nixosConfigurations.hub = nixpkgs.lib.nixosSystem {
        modules = [
          disko.nixosModules.disko
          sops-nix.nixosModules.sops
          comin.nixosModules.comin
          ./hosts/hub/configuration.nix
        ];
      };
    };
}
