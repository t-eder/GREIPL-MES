import pyodbc
from datetime import datetime
from flask import render_template
from model import app
from config import connectionString

# ---------------------------------------------------------------
# Parameter (bei Bedarf anpassen)
# ---------------------------------------------------------------
LAG_ORT = 'A'                 # Lagerort fuer den Filter
PLATZ_VON = 'C1'            # Lagerplatzbereich von
PLATZ_BIS = 'C99'            # Lagerplatzbereich bis (Textvergleich, inklusive)
ZUSTAND_GEBUCHT = '60'        # M-Zeile mit Status 60 gilt als verbucht/erledigt
TEILEGRUPPE = 'M1'            # Gruppe des Auftrags-Endprodukts (FKOPF.Teil)
PM_NR_A_ZEILE = '2440-21'     # FAPOS.PmNr der A-Zeile (Kabelschneidmaschine)

# ---------------------------------------------------------------
# Abfrage: offene M-Zeilen mit Lagerplatz im Filterbereich.
# Nur Auftraege mit Gruppe M1 und mit einer A-Zeile (FAPOS.Typ = 'A')
# mit PmNr 2440-21 werden ausgegeben, darin nur die M-Zeilen.
# Nur Lagerplaetze innerhalb des Filters werden ausgegeben.
# Auftragskopf (FKOPF) und E-Zeilen (FAPOS.Typ = 'E') werden nicht gefiltert.
# Parameterreihenfolge entspricht den ?-Platzhaltern im SQL.
# ---------------------------------------------------------------
SQL_OFFENE_M_ZEILEN = """
SELECT
    FKOPF.StartTerm,
    FAPOS.Auftrag,
    FKOPF.Teil AS Endprodukt,
    TEILE2.Bez AS Endprodukt_Bez,
    FKOPF.Zustand AS Auftrag_Zustand,
    FAPOS.Zustand AS Pos_Zustand,
    FAPOS.Teil,
    TEILE.Bez AS Bezeichnung,
    FAPOS.MngRest,
    FAPOS.Me AS Mengeneinheit,
    LP.Lag AS Lager,
    LP.LagPlatz AS Lagerplatz
FROM INFRADB.dbo.FAPOS AS FAPOS
INNER JOIN INFRADB.dbo.FKOPF AS FKOPF
    ON FAPOS.Auftrag = FKOPF.Auftrag
INNER JOIN INFRADB.dbo.TEILE AS TEILE
    ON FAPOS.Teil = TEILE.Teil
INNER JOIN INFRADB.dbo.TEILE AS TEILE2
    ON FKOPF.Teil = TEILE2.Teil
INNER JOIN INFRADB.dbo.LAGER AS LP
    ON LP.Teil = FAPOS.Teil
   AND LP.Lag = ?
   AND LP.LagPlatz BETWEEN ? AND ?
WHERE FAPOS.Typ = 'M'
  AND FAPOS.Stat <> 'E'
  AND FAPOS.Zustand < ?
  AND TEILE2.Gruppe = ?
  AND EXISTS (
        SELECT 1
          FROM INFRADB.dbo.FAPOS AS FA
         WHERE FA.Auftrag = FAPOS.Auftrag
           AND FA.Typ = 'A'
           AND FA.PmNr = ?)
ORDER BY FKOPF.StartTerm, FAPOS.Auftrag, FAPOS.Zustand, LP.LagPlatz
"""


def get_offene_m_zeilen():
    """Liefert offene M-Zeilen aus M1-Auftraegen mit A-Zeile 2440-21 und Lagerplaetzen im Filterbereich."""
    params = [
        LAG_ORT, PLATZ_VON, PLATZ_BIS,           # Lagerplatz-Filter (JOIN)
        ZUSTAND_GEBUCHT,                         # FAPOS.Zustand < 60
        TEILEGRUPPE,                             # FKOPF-Endprodukt Gruppe = M1
        PM_NR_A_ZEILE,                           # A-Zeile mit PmNr 2440-21
    ]
    with app.app_context():
        conn = pyodbc.connect(connectionString)
        try:
            cur = conn.cursor()
            cur.execute(SQL_OFFENE_M_ZEILEN, params)
            cols = [c[0] for c in cur.description]
            zeilen = [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            conn.close()

    # DEBUG: Ergebnis der SQL-Abfrage in der Konsole ausgeben
    print(f"[DEBUG kabel] Params: {params}")
    print(f"[DEBUG kabel] Anzahl Zeilen: {len(zeilen)}")
    print(f"[DEBUG kabel] Spalten: {cols}")
    for z in zeilen:
        print(f"[DEBUG kabel] {z}")
    return zeilen


def gruppiere(zeilen):
    """Fasst die M-Zeilen je Auftragsnummer zu Gruppen zusammen (Reihenfolge bleibt erhalten)."""
    gruppen = []
    for z in zeilen:
        if not gruppen or gruppen[-1]['auftrag'] != z['Auftrag']:
            gruppen.append({'auftrag': z['Auftrag'], 'kopf': z, 'zeilen': []})
        gruppen[-1]['zeilen'].append(z)
    return gruppen


BEREICH_TEXT = (f"Lagerort {LAG_ORT}, Plätze {PLATZ_VON} bis {PLATZ_BIS}, "
                f"Teilegruppe {TEILEGRUPPE}, A-Zeile {PM_NR_A_ZEILE}")


@app.route('/kabel/schneidmaschine')
def kabel_schneidmaschine():
    zeilen = get_offene_m_zeilen()
    return render_template(
        'kabel_liste.html',
        titel='Vorratsliste Kabelschneidmaschine',
        bereich=BEREICH_TEXT,
        zeilen=zeilen,
        gruppen=gruppiere(zeilen),
        heute=datetime.today(),
    )
