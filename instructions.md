No GUI app store (Discover/Synaptic) is installed in that image by default. Install apps from the terminal inside the desktop:

- **KDE Discover (GUI app store):**
  ```bash
  sudo apt-get update && sudo apt-get install -y plasma-discover plasma-discover-backend-flatpak
  ```
  Then launch **Discover** from the KDE application menu (Start → System/Utilities, or search “Discover”).

- **APT (terminal):**
  ```bash
  sudo apt-get update
  sudo apt-get install -y <package>
  ```

- **Flatpak** (optional, wider app catalog):
  ```bash
  sudo apt-get install -y flatpak plasma-discover-backend-flatpak
  flatpak remote-add --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo
  ```

Run these in the desktop terminal (Konsole) at `http://localhost:5000`. If `sudo` prompts, the default lsio/webtop `abc` user is passwordless for sudo in most setups; if not, use `docker exec -u 0 debian-kde ...`.