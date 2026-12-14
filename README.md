# Padel-Alarm

Meldet per Push-Nachricht, wenn in einem deiner Playtomic-Clubs zu einer deiner Wunschzeiten ein Platz frei wird, zum Beispiel nach einer Stornierung. Gebucht wird nie automatisch: die Nachricht öffnet die Buchung bei Playtomic, bezahlt wird dort.

## So hängt es zusammen

| Teil | Wo es läuft | Was es tut |
| --- | --- | --- |
| `waechter.py` | GitHub Actions, etwa alle 5 bis 15 Minuten | liest die öffentlich sichtbaren freien Plätze, vergleicht sie mit den Suchzeiten, schickt Push-Nachrichten |
| `index.html` | GitHub Pages, auf dem Handy als App | Clubs, Suchzeiten und Feinheiten einstellen, aktuell freie Plätze ansehen |
| ntfy | App auf dem Handy | stellt die Push-Nachrichten zu und reicht die Einstellungen aus der App an den Wächter weiter |

Der Wächter merkt sich seinen Stand in der Datei `state.json` im Zweig `state` dieses Projekts. Der geheime Kanalname steht nur im Geheimnis `NTFY_TOPIC`, nie in einer Datei.

## Einrichten

1. ntfy-App installieren und einen geheimen Kanalnamen abonnieren (8 bis 60 Zeichen aus Buchstaben, Ziffern, `-` und `_`).
2. Dieses Projekt öffentlich bei GitHub anlegen und die Dateien hochladen.
3. Settings > Pages: aus dem Zweig `main` veröffentlichen.
4. Settings > Secrets and variables > Actions: Geheimnis `NTFY_TOPIC` mit dem Kanalnamen anlegen.
5. Die Datei `.github/workflows/padel-alarm.yml` anlegen und den Inhalt von `zeitplan.txt` hineinkopieren.
6. Actions > Padel-Alarm > Run workflow. Auf dem Handy erscheint „Der Wächter läuft“.
7. `https://DEINNAME.github.io/padel-alarm/` auf dem Handy öffnen, zum Startbildschirm hinzufügen, Kanalnamen eingeben, Clubs und Zeiten speichern.

Der Inhalt für Schritt 5 liegt als `zeitplan.txt` bei.

## Rücksicht und Grenzen

- Der Wächter liest nur, was Playtomics Clubseiten jedem Besucher ohne Anmeldung zeigen. Er meldet sich nirgends an und kennt kein Passwort.
- Höchstens eine Anfrage pro Sekunde, höchstens 24 pro Lauf, mit ehrlicher Kennung. Lehnt Playtomic eine Anfrage ab, macht der Wächter eine Pause (30 Minuten, dann länger) und umgeht nichts.
- Die Schnittstelle ist nicht dokumentiert und Playtomics robots.txt schließt sie für Suchmaschinen aus. Playtomic kann sie jederzeit ändern oder Abfragen von GitHub sperren. Dann meldet der Wächter das per Push.
- GitHub startet geplante Läufe frühestens alle 5 Minuten und oft verspätet. Ein sehr begehrter Platz kann schneller wieder weg sein.
- In einem öffentlichen Projekt schaltet GitHub Zeitpläne ab, wenn 60 Tage lang nichts passiert ist. Dann unter Actions auf „Enable workflow“ klicken.

## Selbst ausprobieren

```
NTFY_TOPIC=dein-kanalname python3 waechter.py --state state.json
```

Braucht Python 3.9 oder neuer, sonst nichts.

Schrift in der App: Barlow Condensed, © The Barlow Project Authors, SIL Open Font License 1.1.
