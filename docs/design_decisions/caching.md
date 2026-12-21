[← Index](../design_decisions.md)

# Caching

Wann ein Vorgang oder Sitzungstag neu hochgeladen wird. Die Schlüssel haben kein TTL. Ein
voller Neubau eines Bestands heißt: die Einträge des Präfixes löschen (bleiben die zugehörigen
`tried:`-Einträge, zählt der Neubau in den Metriken als `retried`). Eine eingebaute
Versionskonstante gibt es bewusst nicht; ein gezielter Neubau ändert den Fingerprint
(Beispiel: DD-071).

| Präfix | Inhalt | DD |
|---|---|---|
| `vg2:` | Fingerprint je PARLIS-Vorgang bzw. Beteiligungsprozess | DD-052 |
| `sz:` | Fingerprint der Termine (+ Fristen, + Tagesordnung) je Tag | DD-066, DD-070, DD-076 |
| `tried:` | Fingerprint des letzten Bauversuchs je `vg2:`-/`sz:`-Eintrag. Nur für die Metriken (neu, geändert oder wiederholt), entscheidet nie über einen Treffer | DD-082 |
| `llm-semantics:` | LLM-Ergebnis je Dokument und Prompt | DD-020 |
| `vorgang-kurztitel:`, `vorgang-ressort:` | LLM-Ergebnis je Vorgang | DD-053, DD-055, DD-063 |
| `drucks-hash:` | Hash hochgeladener Drucksachen für TOPs | DD-070 |
| `metrics-last-success` | Zeit des letzten erfolgreichen Laufs, für den Metrik-Heartbeat | DD-082 |
| `beteiligungsfristen` | Frist, Titel, Links und Entwurf-Hash je hochgeladenem Beteiligungsprozess. Zustand, kein Cache: nicht löschen (die Fristen fielen aus dem Kalender), neu aufbauen über die Beteiligungs-`vg2:`-Einträge | DD-076 |

<a id="dd-073"></a>
## DD-073: Redis ist Pflicht — ohne Redis keine Arbeit

**Kontext:** Ohne Cache baut ein Lauf jeden Vorgang neu, lädt alle PDFs und zahlt alle
LLM-Calls erneut. Der Dry-Run, der ohne Redis lief, ist entfernt (GitHub #122).

**Entscheidung:** Ist Redis beim Start nicht erreichbar (nach drei Wiederholungen), bricht der Lauf
ab: `RedisUnavailableError`, eine Alarm-Nachricht an Mattermost, Exit-Code 1. Fehlt `[cache]`,
gilt `localhost:6379`; ein stiller Lauf ohne Cache ist nicht vorgesehen.

Fällt Redis **während** des Laufs aus, ist ein Lesefehler kein Cache-Fehltreffer (GitHub #105):
`get_raw` wirft `RedisUnavailableError`.
- Prüft die Pipeline ein Item gegen `vg2:`/`sz:`, wird es übersprungen (nicht gebaut, nicht
  hochgeladen) und gezählt; der Laufbericht zeigt „Cache errors: N“. Der Lauf läuft weiter —
  jeder Zugriff hat schon drei Wiederholungen hinter sich, ein Abbruch nach N Fehlern
  brächte nichts.
- Scheitert ein Lesezugriff erst beim Bauen (LLM-Caches), scheitert das Item: kein LLM-Call,
  kein Upload, kein Cache-Eintrag, im Bericht unter „Failed“; der nächste Lauf baut es neu. Ein
  Rückfall (ohne LLM-Felder, Kurztitel = `titel`) bliebe sonst gecacht, sobald Redis beim
  Speichern wieder da ist.
- TOP-Hash (DD-070): wie „noch nicht hochgeladen“, der Tag wird erneut versucht.

**Konsequenz:** Cloud Run wiederholt einen gescheiterten Start einmal, das gibt bis zu zwei
Alarme. Die Summe „Found“ im Bericht enthält die Cache-Fehler nicht; die eigene Zeile nennt sie.

<a id="dd-052"></a>
## DD-052: Fingerprint des PARLIS-Records im `vg2:`-Cache

**Kontext:** Der Schlüssel war nur die Vorgangs-ID, jeder Eintrag ein Treffer. Ein Vorgang
blieb auf dem Stand des ersten Uploads (Issue #46). Der Record liegt bei jedem Lauf ohnehin
vollständig vor.

**Entscheidung:**
1. `vg2:<vorgangs_id>` speichert einen Fingerprint. Weicht er ab, wird der Vorgang mit
   denselben stabilen IDs neu gebaut und hochgeladen.
2. Gehasht wird, was Fortschritt anzeigt: je Fundstelle Rohtext + `pdf_url` (sortiert) und
   „Aktueller Stand". Dazu ein Marker `postparl-kraft`, wenn eine Fundstelle eine
   Gesetzblatt-Nr. trägt: der einmalige Neubau gecachter Gesetze für DD-071. Bei einem
   Gesetzentwurf der Landesregierung auch die Entwurf-Kandidaten aus dem Register des
   Beteiligungs-Scrapers (Marker `entwuerfe` + Slugs, DD-079). Der Marker `zahlenformat` baut
   alle gecachten Vorgänge einmal neu (DD-081), `landesregierung-bw-2` lädt sie nach dem Löschen
   aller BW-Vorgänge neu hoch (GitHub #219/#220: das Backend vereinigt `initiatoren` und
   `autoren`, ein erneuter Upload allein ließe die alten Namen stehen). Der erste Marker
   `landesregierung-bw` lief vor dem Löschen und war damit verbraucht.
3. Nicht gehasht: vom Parser abgeleitete Felder (sonst invalidiert jede Parser-Verbesserung
   alles), die Reihenfolge, Titel/Initiative/Sachgebiet/Typ/Deskriptoren, sonst kein Scraper-Output.
4. Ein Vorgang mit noch fehlendem PDF (Issue #66) oder künftiger Fundstelle (DD-068) wird
   nicht gecacht.
5. **Beteiligungsportal** (Issue #104): `vg2:<slug>` hält den Fingerprint aus Status (Liste),
   Titel, Ministerium, PDF-Links (URL + Titel), Kommentarfrist (DD-075) sowie den Markern `fristen` (DD-076), `entwuerfe` (DD-079), `zahlenformat` (DD-081) und `landesregierung-bw-2`. Dafür wird die
   Detailseite schon beim Listen gelesen, ein Request je Prozess und Lauf (derzeit ~6) —
   nur so fällt ein neues PDF auf. Scheitert der Abruf, gibt es
   keinen Fingerprint: kein Treffer, kein Cache-Eintrag.

**Konsequenz:** Neue abgeleitete Felder erreichen abgeschlossene Vorgänge erst nach Löschen
der `vg2:`-Einträge. Ein Neubau lädt die PDFs erneut; LLM-Calls fallen nur für neue
Dokumente an. Ein unter gleicher URL ausgetauschtes PDF bleibt unbemerkt (#73). Die alten
Beteiligungs-Einträge (Vorgang-JSON) treffen nie und werden einmal neu gebaut.

<a id="dd-066"></a>
## DD-066: Fingerprint der Termine im `sz:`-Cache

**Kontext:** Wie DD-052, für Sitzungen: Der Schlüssel war nur das Datum, nach dem ersten Lauf
erreichte keine Änderung mehr das Backend (Issue #85).

**Entscheidung:** `sz:sha256(datum)` speichert den Fingerprint der Termine des Tages: je
Termin UID, `DTSTART`, SUMMARY, geparstes Gremium und `nummer`, dazu die Wahlperiode;
sortiert. Anders als DD-052 auch Parser-Werte: ein Neu-Upload kostet nur einen `PUT`. Nicht
gehasht: `DTEND`, `DTSTAMP`.

**Konsequenz:** `PUT` ersetzt den ganzen Tag, ein entfallener Termin verschwindet damit. Ein
Tag, dessen Termine alle entfallen, fällt aus dem Feed; seine Sitzung bleibt im Backend
(DD-069).
