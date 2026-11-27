{
  description = "hub: the one box that hosts everything (see docs/nixos-migration.md)";

  inputs = {
    # Stable channel. Moving to the next one is the twice-yearly release upgrade: a
    # reviewed PR with the release notes read. Within a channel, Renovate refreshes
    # flake.lock weekly, which is how security fixes arrive.
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

    # Declarative disk layout, used by nixos-anywhere at install time.
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    { nixpkgs, disko, ... }:
    {
      nixosConfigurations.hub = nixpkgs.lib.nixosSystem {
        modules = [
          disko.nixosModules.disko
          ./hosts/hub/configuration.nix
        ];
      };
    };
}
