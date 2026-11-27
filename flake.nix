{
  description = "vnflight: play Ren'Py visual novels from the command line or over MCP";

  inputs = {
    # The environment games run in. Its glibc must be at least as new as the
    # one the system's graphics drivers were built with, so this follows a
    # recent nixpkgs (override it with your system's if games find no GPU).
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    # Python for vnflight itself: MCP mode needs mcp 1.x (mcp>=1.26,<2).
    nixpkgs-python.url = "github:NixOS/nixpkgs/nixos-26.05";
  };

  outputs = { self, nixpkgs, nixpkgs-python }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f system nixpkgs.legacyPackages.${system});
      pythonFor = system: nixpkgs-python.legacyPackages.${system}.python3;
      version = "0.9.0";
    in
    {
      packages = forAllSystems (system: pkgs:
        let
          python = (pythonFor system).withPackages (ps: [ ps.mcp ]);

          # The flat release layout: the entry point, its runtime, the shim
          # and the config template in one (read-only) folder.
          files = pkgs.runCommand "vnflight-files-${version}" { } ''
            mkdir -p $out/share/vnflight
            cp ${./dist/vnflight.py} $out/share/vnflight/vnflight.py
            cp ${./dist/_vnflight_runtime.py} $out/share/vnflight/_vnflight_runtime.py
            cp ${./vnflight.rpy} $out/share/vnflight/vnflight.rpy
            cp ${./vnflight.default.json} $out/share/vnflight/vnflight.default.json
          '';

          # vnflight runs inside an FHS environment, so the games it starts
          # (an SDK's renpy.sh or a built game's own launcher) inherit it.
          vnflight = pkgs.buildFHSEnv {
            pname = "vnflight";
            inherit version;
            runScript = "${python}/bin/python3 ${files}/share/vnflight/vnflight.py";
            # Hints name this command rather than the store path of the script.
            profile = "export VNFLIGHT_COMMAND=vnflight";
            # What Ren'Py's bundled runtime loads from the system: graphics,
            # windowing (X11 and Wayland), input, audio. GPU drivers come
            # from the host (/run/opengl-driver).
            targetPkgs = p: with p; [
              libglvnd vulkan-loader
              libx11 libxcursor libxext libxfixes libxi libxinerama
              libxrandr libxscrnsaver libxxf86vm
              wayland libxkbcommon libdecor
              alsa-lib libpulseaudio libsamplerate
              dbus udev
            ];
            extraInstallCommands = ''
              ln -s ${files}/share $out/share
            '';
            meta = {
              description = "Play Ren'Py visual novels from the command line or over MCP";
              homepage = "https://github.com/vnflight/vnflight";
              license = pkgs.lib.licenses.mit;
              mainProgram = "vnflight";
              platforms = pkgs.lib.platforms.linux;
            };
          };
        in
        {
          inherit vnflight;
          default = vnflight;
        });

      apps = forAllSystems (system: pkgs: {
        default = {
          type = "app";
          program = "${self.packages.${system}.vnflight}/bin/vnflight";
          meta.description = "vnflight command line";
        };
      });

      devShells = forAllSystems (system: pkgs: {
        default = pkgs.mkShell {
          packages = [
            ((pythonFor system).withPackages (ps: with ps; [ mcp pytest hypothesis pillow ]))
          ];
        };
      });
    };
}
