# AGENTS.md – Projektregeln

Gilt für alle Agenten/Implementer, die an diesem Repository arbeiten.

## Arbeitsweise

- Ein Arbeitspaket (WP) zugleich. Branch pro WP: `wp-NN-kurzname`. Kleine Commits im Stil von Conventional Commits. Den Merge macht der Nutzer.
- Das aktuelle WP wird genau so umgesetzt wie beschrieben, nicht mehr. Dinge außerhalb des WP höchstens im Abschlussbericht erwähnen.
- Bei Unklarheit nachfragen statt raten.
- Kommunikation auf Deutsch; Code, Kommentare und Commit-Messages auf Englisch.
- Vor Beginn `git fetch` und auf dem aktuellen `origin/main` aufsetzen. Der Nutzer committet und pusht auch selbst (Templates, Beispiel-STL, Einstellungen). Fremde Änderungen werden nie überschrieben.
- Legt der Nutzer zusätzliche Dateien ins Repo (z. B. eine alternative Version des Generators), zuerst mit dem aktuellen Stand vergleichen, dann gezielt übernehmen und im Bericht nennen.

## Projektüberblick

- `fat_plate_generator.py`: die Anwendung. Kern: `build_plate_model()` (Platte bauen), `generate()` (Export), `check_exported_stl()` (Prüfung, warnt nur), `OrientationConfig` (Zusatzdrehungen der Orientierung, Standard 0), `classify_key()` (normal / stabilized / spacebar).
- `corner_radius`: senkrechte konvexe und konkave Umrissecken werden nach Margin/Footprint und Verschiebung gerundet; Radius 0 nutzt den unveränderten Polygonweg, positive Radien verwenden echte CAD-Bögen und eine abgetastete Shapely-Darstellung.
- `edge_fillet` und `edge_chamfer`: obere und untere Außenkanten werden nach dem Extrudieren und vor dem Abziehen der Cutouts bearbeitet; beide Werte dürfen nicht gleichzeitig größer als 0 sein.
- `Settings` und `TemplateSet` (in `fat_plate_generator.py`): alle Einstellungen und Template-Pfade in einem unveränderlichen Objekt; `build_plate_model(kle_path, settings)` und `generate(kle_path, settings, …)` nehmen nur dieses Objekt. Template-Felder sind `stabilizer_2u`, `stabilizer_3u`, `spacebar_6u_*`, `spacebar_6_25u_*` und `spacebar_7u_centered`; neue Einstellungen kommen als Feld dort hinein (mit Validierung in `__post_init__`), nicht als weiterer Funktionsparameter.
- Warnungen werden immer über die zentrale Hilfsfunktion `warn(text, color=...)` ausgegeben; keine Stelle gibt `"WARNING"` direkt mit `print(..., file=sys.stderr)` aus.
- Konfigurationsdatei (TOML, `--config`): `load_config()` / `settings_from_mapping()` lesen sie, `build_parser()` / `settings_from_args()` setzen Vorrang CLI > Config > Default um. Eine neue Einstellung braucht den Schlüssel in `CONFIG_KEYS` bzw. `CONFIG_*_KEYS`, die CLI-Option (`default=None`), den Eintrag in `fat_plate_config.example.toml` (ein Test hält sie gleich den Defaults) und die README-Tabelle.
- `stl-templates/switch_socket.stl`, `stl-templates/switch_socket_wide-caps.stl`, `stl-templates/stabilizer_*.stl` (2 u, 3 u, 6 u, 6,25 u, 7 u): Template-STLs. Die Zuordnung nach Tastenbreite liegt zentral in `template_kind_for_key()`. Die Quellen liegen in `blender-files/`; ein Loader (`load_template()`) und ein Cutter-Bauer (`template_cutter()`) behandeln alle Templates gleich.
- `tools/preview.py`: Draufsicht-PNG einer erzeugten STL.
- `tests/`: pytest-Suite. `tests/layouts/stabilizer_orientation.json` ist das Testlayout.
- `docs/`: Preview-Bilder. `ROADMAP.md`, `CHANGELOG.md`, `README.md`: Plan, Änderungen, Anleitung.

## Befehle (PowerShell)

```powershell
python -m pip install -r requirements-dev.txt   # einmalig, inkl. Tests und Preview
python -m pytest                                # Tests
python .\fat_plate_generator.py                 # Beispiel erzeugen
python .\fat_plate_generator.py --config .\fat_plate_config.example.toml   # mit Config-Datei
python .\tools\preview.py plate.stl --layout my_layout.json --output plate.png
```

## Geometrie und Genauigkeit

- Keine Werte runden, auf ein Raster snappen oder glätten. Alles bleibt präzise und exakt. Ungenauigkeiten werden an der Quelle behoben (Blender-Dateien, Templates), nicht im Code kaschiert. Mängel in Templates im Bericht melden, nicht verstecken.
- Transformationsreihenfolge: Rotation je Stabilizer um dessen Switch-Zentrum, dann Gesamttransformation um den Ursprung, dann Verschiebung, sodass die Bounding-Box bei (0, 0) beginnt. Rotationen und Spiegelung sind exakte Integer-Matrizen auf den 2D-Daten, es entstehen keine gespiegelten CAD-Körper.
- Die Ausschnitte werden nur gedreht, nie gespiegelt (die Spiegelung der Ganzplatten-Transformation gilt nur für Tasten und Plattenumriss). Es gibt zwei Ausnahmen, beide als exakte Integer-Matrix im Template-Koordinatensystem vor der Rotation (es entsteht kein gespiegelter CAD-Körper): die linke Off-Center-Spacebar (`--spacebar-position off-centered-left`) ist das gespiegelte rechte Template (`MIRROR_X_MATRIX`), und Stabilizer und Spacebar werden an der Längsachse gespiegelt (`MIRROR_Y_MATRIX`), wenn der Nutzer `stab_mirror_horizontal`, `stab_mirror_vertical` oder `stab_mirror_spacebar` einschaltet. Die Spacebar ist waagerecht und folgt `stab_mirror_horizontal` (Ausnahme: ein um 90°/270° gedrehter Spacebar-Cutout folgt `stab_mirror_vertical`); `stab_mirror_spacebar` kehrt das für die Spacebar um (allein: nur die Spacebar gespiegelt; zusammen mit dem Schalter ihrer Richtung: Spacebar wieder in der Ausgangslage). Positions-Spiegel (links) und Optionen-Spiegel an einer Spacebar ergeben zusammen eine Drehung um 180°. Wide-Caps und normale Sockel werden nie gespiegelt.
- Die Rotationsoptionen in `OrientationConfig` sind Zusatzdrehungen (Offsets) mit Standard 0 (`global_mirror_x` aus). Die Grundausrichtung steht fest im Code: `TEMPLATE_BASE_ROTATION` (je Klasse), `CUTOUT_FRAME_ROTATION` und `KLE_TO_CAD_MATRIX`. Die Werte hat der Nutzer nach Sichtprüfung festgelegt; nicht ohne Auftrag ändern.
- Die exportierte STL wird nur im Speicher geprüft, nie repariert, nach Komponenten gefiltert oder neu exportiert.
- Socket, Stabilizer und Spacebar laufen durch denselben Code. Keine Sonderwege je Template, keine stille Glättung von Schrägen, keine Konturen weglassen.
- Die Bounding Boxen der Templates sind fest (`TEMPLATE_BOUNDING_BOXES`, aus `TEMPLATE_WIDTH_UNITS × UNIT`) und werden nur geprüft (Warnung), nie angepasst. Neue Toleranzen nur mit Begründung, benannter Konstante und Eintrag in der README; die bestehenden stehen dort.

## Dateien und Abhängigkeiten

- Keine Dateien umbenennen oder verschieben und keine Template-STLs ändern, außer das WP verlangt es. Die Templates baut der Nutzer in Blender.
- Neue Dependencies nur mit Begründung. Dev-Tools gehören in `requirements-dev.txt`, nicht in `requirements.txt`.
- Generierte STLs nicht committen. Ausnahmen: die Template-STLs und `fat_plate_export_example.stl`.
- Zeilenenden bestehender Dateien nicht ändern (`.gitignore` hat CRLF, alle anderen Dateien LF).

## Tests

- `python -m pytest` vor jedem Abschluss. Der Lauf dauert mehrere Minuten, weil das 100%-Layout einmal pro Lauf gebaut wird.
- Neue Funktionalität bekommt Tests. Erwartungen wenn möglich aus der Konfiguration ableiten, statt Zahlen festzuschreiben.
- Tests, die exakte Templates voraussetzen, dürfen nur mit einem Marker (xfail, nicht strikt) versehen werden, wenn der Mangel an den Templates liegt, mit Begründung und Eintrag in `ROADMAP.md`; der Marker wird entfernt, sobald die Templates exakt sind. Derzeit gibt es keinen solchen Marker.

## Kompatibilität und Doku

- Windows-kompatibel: `pathlib` verwenden, keine Shell-Annahmen (Nutzer arbeitet mit PowerShell).
- README bei CLI-Änderungen aktuell halten, `CHANGELOG.md` bei jeder sichtbaren Änderung ergänzen, Status in `ROADMAP.md` pflegen.
- Die Versionsnummer steht in `VERSION` (Generator) und im Titel der README. Erhöhen macht der Nutzer.

## Abschluss eines WP

- Am Ende immer den Abschlussbericht im vom WP vorgegebenen Format liefern.
- Definition of Done: Akzeptanzkriterien erfüllt, Tests grün (`python -m pytest`), Bericht geliefert.
