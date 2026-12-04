# E85 OBD Logger — Windows

Application PC légère pour enregistrer les paramètres OBD-II essentiels (via adaptateur **ELM327 USB, Bluetooth COM ou Wi-Fi**) afin d'ajuster une cartographie **Stage 1 E85** dans l'onglet **Ajustage & Logs ELM327** de **E85 Stage 1 Studio**.

## Fonctionnalités
- **Mode dédié démarrage à froid** : saisie de la température extérieure (°C), heures d'arrêt, priorité haute sur `RPM` (`010C`) et tension batterie (`0142` / `ATRV`) pour mesurer précisément le temps de démarreur et les chutes de régime post-accroche.
- **PIDs ciblés (léger et rapide, même sur KWP2000)** : `RPM`, `CLT`, `IAT`, `STFT`, `LTFT`, `Load`, `Spark`, `MAP`, `TPS`, `Speed`, `MAF`, `Lambda` wideband (`0124`/`0134`/`0144`), `O2` narrowband (`0114`), `Rail HP` (`0123`), `Vbat`, boucle carburant (`0103`).
- **Auto-détection des PIDs supportés** (`0100`, `0120`, `0140`) au branchement pour éviter les temps morts.
- **Codes défauts & ratés** : lecture automatique des DTC en début et fin de session (`Mode 03` + `Mode 07`) et tentative de lecture des compteurs de ratés (`Mode 06` CAN).
- **Confidentialité** : ne lit jamais le VIN (`Mode 09 02`).
- **Mode Simulation intégré** : génère une vraie courbe de démarrage à froid E85 pour tester l'application et le site web hors-ligne.
- **Export** : `.e85log.json` (schéma `e85_obd_log_v1`) + copie `.csv` (séparateur `;`) dans `Documents\E85_OBD_Logs\`.

## Lancement direct (Python)
```bat
launch_logger.bat
```

## Générer l'exécutable autonome (`E85_OBD_Logger.exe`)
```bat
build_exe.bat
```
L'exécutable est produit dans `dist\E85_OBD_Logger.exe`.

## Publication gratuite sur GitHub Releases (0 bande passante sur Render)
1. Créez un dépôt GitHub **public** dédié, par exemple `Augustin-29/E85_OBD_Logger`.
2. Créez une **Release** (`v1.0.0`) et joignez `E85_OBD_Logger.exe` (et plus tard `E85_OBD_Logger.apk`).
3. Sur **Render.com → Environment**, renseignez :
   - `OBD_APP_REPO_URL` = `https://github.com/Augustin-29/E85_OBD_Logger`
   - `OBD_APP_WIN_URL` = `https://github.com/Augustin-29/E85_OBD_Logger/releases/latest/download/E85_OBD_Logger.exe`
   - `OBD_APP_APK_URL` = `https://github.com/Augustin-29/E85_OBD_Logger/releases/latest/download/E85_OBD_Logger.apk`
