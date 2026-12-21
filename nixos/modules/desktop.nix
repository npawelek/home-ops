{ config, inputs, pkgs, ... }:
{
  services.desktopManager.plasma6.enable = true;
  # Plasma 6 leaves KCalc out of the default set.
  environment.systemPackages = [ pkgs.kdePackages.kcalc ];

  services.displayManager.sddm = {
    enable = true;
    wayland.enable = true;
  };

  # Plasma's Bluedevil applet only appears when this is on.
  hardware.bluetooth = {
    enable = true;
    powerOnBoot = true;
  };
  # powerOnBoot only applies when bluetoothd starts. After suspend the adapter often comes
  # back soft-blocked or powered off, which leaves the Bluetooth keyboard and mouse dead at
  # the lock screen. Unblock and power it on after every resume, retrying while it re-enumerates.
  powerManagement.resumeCommands = ''
    ${pkgs.util-linux}/bin/rfkill unblock bluetooth
    for _ in $(seq 1 15); do
      ${config.hardware.bluetooth.package}/bin/bluetoothctl power on && break
      sleep 1
    done
  '';

  security.rtkit.enable = true;
  services.pipewire = {
    enable = true;
    alsa.enable = true;
    alsa.support32Bit = true;
    pulse.enable = true;
  };

  # Alt+C / Alt+V copy and paste in every app (sent as Ctrl+C / Ctrl+V). Ctrl+C/V still
  # work. In a terminal Alt+C is Ctrl+C, so it interrupts instead of copying.
  services.keyd = {
    enable = true;
    keyboards.default = {
      # Skip the Razer Nostromo so input-remapper can grab it.
      ids = [ "*" "-1532:0111" ];
      settings.alt = {
        c = "C-c";
        v = "C-v";
      };
    };
  };

  # Electron apps (VS Code) run native Wayland instead of XWayland: sharp text on Plasma.
  environment.sessionVariables.NIXOS_OZONE_WL = "1";

  # Fonts for apps that ask fontconfig; Plasma's own fonts are set in home/npawelek.nix.
  fonts = {
    packages = with inputs.apple-fonts.packages.${pkgs.stdenv.hostPlatform.system}; [ sf-pro sf-mono ];
    fontconfig.defaultFonts = {
      sansSerif = [ "SF Pro Text" ];
      monospace = [ "SF Mono" ];
    };
  };

  # Extensions install from AMO on first start and auto-update; force_installed means
  # they cannot be removed in the UI, only here. Keys are the add-on IDs.
  programs.firefox = {
    enable = true;
    policies.ExtensionSettings =
      let
        amo = slug: {
          install_url = "https://addons.mozilla.org/firefox/downloads/latest/${slug}/latest.xpi";
          installation_mode = "force_installed";
        };
      in
      {
        "{446900e4-71c2-419f-a6a7-df9c091e268b}" = amo "bitwarden-password-manager";
        "uBlock0@raymondhill.net" = amo "ublock-origin";
        "{73a6fe31-595d-460b-a920-fcc0f8843232}" = amo "noscript";
        "sponsorBlocker@ajay.app" = amo "sponsorblock";
      };
  };
}
