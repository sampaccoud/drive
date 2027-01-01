{
  description = "La Suite Drive: development environment with Nix, without Docker";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      # `nix develop`, then `bin/nix-dev up`: see docs/nix.md.
      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = with pkgs; [
            # Services, the ones of compose.yaml
            postgresql_16
            redis
            rustfs
            awscli2
            keycloak
            nginx
            mailpit
            process-compose
            # Backend: uv installs the locked dependencies in src/backend/.venv
            python313
            uv
            python313Packages.python-dotenv
            gettext
            pandoc
            # Frontend and mail templates
            nodejs_22
            yarn
            curl
          ];
          env = {
            # Use this Python, never one uv downloads.
            UV_PYTHON = "${pkgs.python313}/bin/python3";
            UV_PYTHON_DOWNLOADS = "never";
            # Read by bin/nix-dev: where to copy Keycloak from, nginx's MIME types.
            DRIVE_NIX_KEYCLOAK = "${pkgs.keycloak}";
            DRIVE_NIX_NGINX_MIME_TYPES = "${pkgs.nginx}/conf/mime.types";
            # Libraries the wheels load at run time (thumbnails, file types).
            LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath (
              with pkgs;
              [
                stdenv.cc.cc.lib
                zlib
                file
                cairo
                pango
                gdk-pixbuf
                glib
              ]
            );
          };
        };
      });
    };
}
