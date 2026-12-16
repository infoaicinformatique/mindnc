# Retour automatique au mode jour après l'indexation de nuit

La nuit, `ia-nuit` réserve les cartes d'IA-Station à l'indexation d'Atlas jusqu'à 06:30, même quand l'indexation
est finie depuis longtemps (souvent en 2 minutes une fois le chargement initial fait). Ce dispositif rend
les cartes au mode jour dès que le bilan de la nuit dit « ✅ terminée », pour pouvoir se servir de l'IA.

Fonctionnement : sur AIServer, un minuteur systemd regarde toutes les 10 minutes, de 00:40 à 05:50,
`data/app/derniere_nuit.json`. Si le bilan est celui de cette nuit et que l'issue est `ok`, il lance une
seule fois `ia-nuit retablir` sur IA-Station par SSH. La clé SSH utilisée ne peut lancer que cette commande.
Rien ne change si l'indexation est arrêtée à l'heure de fin ou en échec : le mode jour revient à 06:30.
La nuit suivante démarre normalement à 00:30 (`retablir` ne désactive pas le minuteur d'`ia-nuit`).

## 1. Sur AIServer : clé dédiée

```bash
ssh-keygen -t ed25519 -N '' -C 'atlas-retour-jour' -f /root/.ssh/ia-nuit-retour
cat /root/.ssh/ia-nuit-retour.pub      # à copier pour l'étape 2
```

## 2. Sur IA-Station : autoriser cette clé pour « ia-nuit retablir » seulement

Ajouter UNE ligne à `~aic/.ssh/authorized_keys` (remplacer `ssh-ed25519 AAAA…` par la clé de l'étape 1) :

```
command="sudo -n /usr/local/bin/ia-nuit retablir",from="192.168.100.236",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAA… atlas-retour-jour
```

Puis autoriser cette seule commande sans mot de passe :

```bash
echo 'aic ALL=(root) NOPASSWD: /usr/local/bin/ia-nuit retablir' | sudo tee /etc/sudoers.d/ia-nuit-retablir
sudo chmod 440 /etc/sudoers.d/ia-nuit-retablir && sudo visudo -cf /etc/sudoers.d/ia-nuit-retablir
```

## 3. Sur AIServer : test puis activation

```bash
ssh -i /root/.ssh/ia-nuit-retour aic@aistation retablir   # le jour : doit dire « Modele de jour pret » sans rien casser
cp /opt/docker/mindnc/deploy/retour-jour/pbkb-retour-jour.{service,timer} /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now pbkb-retour-jour.timer
systemctl list-timers pbkb-retour-jour.timer
```

Le lendemain matin : `journalctl -u pbkb-retour-jour.service --since today` et, sur IA-Station,
`sudo ia-nuit etat`.

## Retirer

```bash
systemctl disable --now pbkb-retour-jour.timer             # AIServer
sudo rm /etc/sudoers.d/ia-nuit-retablir                    # IA-Station, puis retirer la ligne de authorized_keys
```

Réglages (variables d'environnement du script) : `IA_STATION` (défaut `aic@aistation`), `CLE`,
`DEBUT_NUIT` (même valeur que `PBKB_NIGHT_START`), `DEPOT`.
