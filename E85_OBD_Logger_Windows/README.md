# E85 OBD Logger v2.2 — Windows

Application PC **PyQt6** au design sombre identique à **E85 Stage 1 Studio**, avec icône dédiée `E85` et barre de titre sombre intégrée.

## Interfaces supportées
- **J2534 PassThru VCI** (**Scanmatik 2 Pro / SM2 Pro**, Tactrix OpenPort 2.0, Mini-VCI, Godiag, DrewTech…) :
  - Détection automatique de tous les pilotes `PassThruSupport.04.04` (64-bit direct **et** 32-bit automatique via `bridge32\sm2_bridge32.exe`).
  - **CAN / D-CAN 500 kbps** + requêtes **BMW/MINI UDS** (`22 F4 34` / `22 F4 24` et `LAMSONI 22 5A 50` sur DME `0x12`) pour récupérer le **Lambda large bande** sur MINI R55/R56 `MEV17.2` même s'il n'est pas annoncé dans le masque `0120`.
  - **K-Line ISO 14230-4 Fast Init** (broche 7, avec commutation `_PS` sur SM2 Pro) + **ISO 9141-2 5-Baud**, et lecture native **PSA Bosch ME7.4.4 KWP2000** (`21 Cx 80 01` sur adresse physique `0x10`, variantes `classic` et `ext`, + DTC `17 FF 00`) pour 206 CC Non-Mux / Euro-2-3.
- **ELM327 Bluetooth Low Energy (BLE 4.0/5.0)** sans port COM (`bleak`, 6 profils GATT + auto-détection) — supporte aussi `21 Cx 80 01` via `ATSH 81 10 F1`.
- **ELM327 USB / Bluetooth Classic** (port COM virtuel via `pyserial`).
- **ELM327 Wi-Fi** (TCP `192.168.0.10:35000`).
- **Mode Simulation (Démo hors-ligne)** : génère une courbe réaliste de démarrage à froid E85.

## Correctifs v2.2
- **Courbe `O2 (V)` bande étroite automatique** : sur les véhicules sans sonde large bande (`TU5JP4` ME7.4.4, `EW10J4` IAW 48P2), le bouton passe automatiquement en **O2 (V)** et trace la sonde amont `0–1 V` avec la ligne de référence `0,45 V`.
- **EW10J4 (Magneti Marelli IAW 48P2.38)** : support natif EOBD Mode `01` (`BE 3E F8 11`, 18 PIDs dont `STFT 0106`, `LTFT 0107`, `O2 0114`) + fallback KWP2000 `21 C0/C1/C2 80 01` distinct du Bosch ME7.4.4 via le code fournisseur `0x02` dans `21 80` (et `21 C0` de 20 octets).
- **Détection des démarrages rapides** (`0 → ≥ 640 tr/min` sur K-Line ~3 Hz) et suppression du doublon `FW FW:` sur Scanmatik 2 Pro.

## Correctifs v2.1
- **Bascule d'interface sans redémarrage** (BLE ↔ J2534 SM2 Pro ↔ COM ↔ Wi-Fi ↔ Simulation) : déconnexion asynchrone non bloquante, annulation possible pendant la connexion, garde anti-collision sur les signaux tardifs, et remise à zéro automatique des tuiles KPI et du graphique.
- **206 CC / PSA Bosch ME7.4.4 (KWP2000 `21 Cx 80 01`)** : suppression du faux décodeur `21 A0` (octets de télécodage véhicule) et ajout des formules exactes issues de `15Tb00000sw.hex` / `15Tb00000sw.a2l` (régime, batterie, temp. eau `tmot`, temp. air `tans`, avance `zwout`, charge `rl`, MAP `ps_w`, papillon `wdkba`, vitesse `vfzg`, sonde O2 `usvk`, boucle `B_lr`, et `STFT fr_w` / `LTFT fra_w` sur variante `ext`), fonctionnel en **J2534** et en **ELM327**.
- **Compteur de PIDs exact** (ne force plus 13 PIDs factices lorsque `0100` répond explicitement) et bouton **Scan PIDs** (rapport hex brut lecture seule copiable en un clic).
- **Lambda large bande** priorisé sur **`0134`** (Bosch LSU 4.9) avant `0124` / `0144`, y compris en ELM327 BLE.
- **Confidentialité** : aucun VIN lu ni stocké (`Mode 09 02` jamais envoyé).

## Lancement & compilation `.exe`
- Installation des dépendances (une fois) : `install_deps.bat`
- Lancement direct : `launch_logger.bat`
- Compilation autonome (`dist\E85_OBD_Logger.exe`, icône `E85` + pont J2534 32-bit embarqués) : `build_exe.bat`

## Dossier des logs
Par défaut : `Documents\E85_OBD_Logs\` (bouton **Dossier logs** dans l'application).
