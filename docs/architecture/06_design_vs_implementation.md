# 06 — Design vs. Implementation (Abgrenzung & Kritische Würdigung)

> **Stand:** Sprint 6.3 (Pre-Freeze Baseline vor Laravel-Integration)  
> **Bezugsdokumente (read-only):** [`docs/typ/design_framework.typ`](../typ/design_framework.typ) (Microservice-Begründung & generisches Framework-Konzept) und [`docs/typ/design_trees.typ`](../typ/design_trees.typ) (5-stufiges Validierungskonzept am Beispiel von Baumdaten).

Dieses Dokument hält systematisch fest, wo der implementierte **Winnow-Prototyp** exakt dem theoretischen Vorkonzept folgt, wo er bewusst erweitert oder anders zugeschnitten wurde und welche Konzepte wegen zeitlicher Priorisierung oder höherer Architektur-Komplexität in den **Ausblick (Future Work)** verschoben wurden. Es dient als Referenz für die Kapitel *Abgrenzung*, *Kritische Würdigung* und *Ausblick* der Bachelorarbeit.

---

## 1. Übersicht der 5 Validierungsstufen (Mapping Vorkonzept → Winnow)

Im theoretischen Konzept ([`design_trees.typ`](../typ/design_trees.typ), Tabelle *Validierungsstufen im Überblick*) sind **fünf Stufen** definiert. In der Implementierung wurden **Stufen 1–4** umgesetzt (Stufe 3 unter dem Begriff *Governance*, Stufe 4 bewusst verschlankt), während **Stufe 5** gezielt ausgeklammert wurde:

| Stufe (`design_trees.typ`) | Bezeichnung in Winnow | Status | Kurzbegründung |
|---|---|---|---|
| **Stufe 1: Formularvalidierung** | **Stage 1 — Validation** (`app/schemas/projects/*.py`) | ✅ Vollständig umgesetzt | Strikte Pydantic-V2-Typ-, Pflichtfeld- und Bereichsprüfung als Fail-Fast-Gatekeeper (`422` RFC 9457) vor jedem Scoring. |
| **Stufe 2: Automatischer Confidence Score** | **Stage 2 — Scoring** (`app/scoring/`) | ✅ Vollständig umgesetzt | Pluggable `ScoringPipeline` + `ScoringRule` (Strategy Pattern) mit $H_n, A_n, T_n, K_n, P_n$ für `tree-app`; $\sum w_i = 1.0$ beim Start validiert. |
| **Stufe 3: Rollenbasierte Validierung** | **Stage 3 — Governance** (`app/governance/`, `/tasks/available`, `/votes`) | ✅ Umgesetzt & architektonisch erweitert | **Nicht übersprungen**, sondern zur zentralen *Governance Authority* aufgewertet (s. §2). |
| **Stufe 4: Trust-Level-System** | **Stage 4 — Trust Evaluation & Advisory** (`TrustLevelRule`, `TrustAdvisor`, `status_ledger.trust_delta`) | 🟡 Teilweise umgesetzt (bewusst verschlankt) | $T_n$-Scoring-Input + reversibles Submitter-`trust_delta` via CTE umgesetzt; Streak-Bonus im Live-Ledger und Reviewer-/Reporter-Deltas bewusst zurückgestellt (s. §3). |
| **Stufe 5: Community-Reporting** | *(nicht implementiert)* | ⏸️ Zurückgestellt (Future Work) | Eigener Meldungs- & Missbrauchs-Workflow außerhalb des BA-MVP-Scopes; technische Basis (`PATCH /override` + append-only Ledger) vorhanden (s. §4). |

---

## 2. Klärung zu „Stufe 3“ — Warum Governance = Stufe 3 ist

Beim Vergleich zwischen `design_trees.typ` und älteren Winnow-Dokumenten fiel scheinbar eine Nummerierungslücke auf (*Stage 1 → Stage 2 → Stage 4*, während *Governance* ohne Nummer danebenstand).

**Tatsächlicher Sachverhalt:**
- **Stufe 3 (*Rollenbasierte Validierung*) wurde nicht weggelassen**, sondern zur eigenständigen **Governance-Engine** (`app/governance/base.py`, `app/services/governance_service.py`, `app/services/voting_service.py`) ausgebaut.
- **Erweiterungen gegenüber `design_trees.typ`:**
  - Statt fester Baum-Rollen (*Projekt-Expert:in*, *Senior-CE*, *CE*, *Standardnutzer:in*) arbeitet Winnow mit vollständig deklarativen, projekt- und entitätsabhängigen `GovernanceTier`s (`role_configs`, `default_config`, `blocked_roles`, gewichtete Votes, `min_trust` pro Rolle — Regel 3).
  - Parallele Finalisierungspfade: Eine Submission sammelt alle erfüllten Tiers; jeder erfüllte Pfad kann die Finalisierung auslösen (z. B. 2 Citizen-Votes *oder* 1 Expert-Vote).
  - Serverseitiger **Self-Review-Schutz**: Einreicher können nicht für eigene Submissions voten (`403 /errors/not-eligible`), und `GET /api/v1/tasks/available?user_id=…` blendet eigene Einreichungen bereits in der Queue aus.
- **Bewusste Abweichungen gegenüber `design_trees.typ`:**
  - *Dynamische Rollen-Beförderung* (`TL ≥ 100` → CE, `TL ≥ 200` → Senior-CE): Rollenhoheit liegt strikt beim Client (*Domain Ownership*); Winnow prüft sowohl `user_role` als auch `user_trust_level` pro Tier, vergibt aber selbst keine Rollen.
  - *Asymmetrische Ablehnungslogik* (*X* Prüfungen, ab *Y* = 50 % endgültige Ablehnung): Vereinfacht auf ein symmetrisches Gewichtsmodell (`approve_weight >= threshold_score` vs. `reject_weight >= threshold_score`). Ein asymmetrischer Reject-Threshold (`reject_threshold_score`) wäre eine kleine, klar abgrenzbare Erweiterung von `GovernanceTier`, ist für den Prototyp aber nicht zwingend nötig.

---

## 3. Detail-Abweichungen in Stufe 4 (Trust-Level-System)

### 3.1 Streak-Bonus: Im Domain-Modell vorhanden, im Live-Ledger bewusst nicht verdrahtet
- **Ist-Zustand im Code:** [`TrustAdvisor`](../../app/scoring/common/trust_advisor.py) implementiert `compute_adjustment()` inklusive `streak_bonus`, `streak_threshold` und `UserSubmissionStats` (vollständig unit-getestet). Im aktiven Sprint-5-Lifecycle-Ledger berechnet [`_target_trust()`](../../app/services/scoring_service.py) jedoch bewusst nur das status-deterministische Ziel (`reward_per_approval` bzw. `-penalty_per_rejection`) aus `TrustAdvisorConfig` und subtrahiert per rekursivem CTE die bisherigen Deltas derselben `supersedes`-Kette.
- **Architektonischer Grund (kein Versehen):** Sobald ein `trust_delta` **pfadabhängig** von früheren *anderen* Submissions wird (wie bei einer 3er-Approval-Serie), bricht die mathematisch exakte Einzelketten-Reversierbarkeit! Wird Submission #2 aus einer Serie nachträglich per `PATCH /override` auf `rejected` gekippt, korrigiert der CTE zwar Kette #2 sauber — der bereits vergebene Streak-Bonus auf Submission #3 (einer fremden Kette) müsste jedoch kaskadierend neu berechnet und rückabgewickelt werden.
- **Bewertung:** **Weiterhin fachlich sinnvoll** (stärkerer Anreiz für konsistente Qualität), im Prototyp aber zugunsten eines deterministischen, fehlerfrei reversiblen Ledgers bewusst zurückgestellt. Eine künftige Umsetzung bräuchte entweder ein zeitfensterbasiertes Bonus-Modell ohne Retro-Storno oder einen periodischen Reconciliation-Job.

### 3.2 Nur Submitter erhält `trust_delta` (kein Reviewer- oder Reporter-Trust)
- **Vorkonzept (`design_trees.typ`):** Neben Einreichern (`+10` / `−10` für Messungen, `+5` / `−5` für Bäume) sollten auch Community-Expert:innen für korrekte/falsche Einschätzungen (`+3` / `−10`) und Meldende für berechtigte Reports (`+8`) Trust-Anpassungen erhalten.
- **Ist-Zustand:** `status_ledger.trust_delta` ist ein einzelner skalarer `int`, der sich ausschließlich auf den Einreicher (`submission.user_id`, explizit mit im `StatusLedgerWebhookPayload` übermittelt) bezieht.
- **Architektonischer Grund:** Mehrparteien-Trust erfordert (1) eine eigene `trust_ledger(user_id, submission_id, delta, reason)`-Tabelle, (2) Mehrparteien-Stornos bei `PATCH /override` (alle Voter einer gekippten Mehrheitsentscheidung müssten einzeln rückabgewickelt bzw. sanktioniert werden) und (3) ein Multi-Recipient-Webhook-Format (`trust_adjustments: list[...]`), was auch die Client-Integration in Laravel deutlich komplexer gemacht hätte.
- **Bewertung:** **Hoch sinnvoll als zentrale Ausbaustufe (Future Work).** Die Datenbasis in Winnow ist bereits vollständig vorhanden: `submission_votes` protokolliert alle Voter append-only, und `PATCH /override` liefert das Ground-Truth-Korrektursignal, anhand dessen künftig korrekte vs. falsche Reviewer-Stimmen bewertet werden können.

### 3.3 Einheitliche Projekt-Trust-Skala statt getrennter Baum-/Messungs-Deltas
- **Vorkonzept:** Eigene Belohnungen für Bäume (`+5`/`−5`) vs. Messungen (`+10`/`−10`).
- **Ist-Zustand:** `TrustAdvisor` hängt auf Projektebene (`ProjectRegistryEntry.trust_advisor`, siehe **ADR-REG-001** in [`02_architecture_patterns.md`](02_architecture_patterns.md)), während Schemas, Pipelines, Thresholds und Governance-Tiers seit Sprint 6.3 pro `entity_type` (`EntityConfig`) getrennt konfigurierbar sind.
- **Bewertung:** **Sinnvoller Kompromiss für den Prototyp**, da Client-Systeme einen einzigen skalaren `users.trust_level` führen. Pro-Entity-Multiplikatoren oder optionale `reward_per_approval`-Overrides auf `EntityConfig` wären später ohne Bruch am Wire-Contract ergänzbar.

---

## 4. Stufe 5 (Community-Reporting) & Sekundärmechanismen

### 4.1 Community-Reporting (Stufe 5)
- **Ist-Zustand:** Nicht implementiert.
- **Grund:** Reporting ist ein eigener fachlicher Workflow (Meldungsgründe, Schwellenwerte für erneute Prüfung, Missbrauchserkennung bei falschen Meldungen, temporäre Ausblendung im Client-UI, Reporter-Trust). Im 3-Monats-Zeitrahmen hatte die saubere Umsetzung des generischen QA-/Governance-Kerns (Ledger, Outbox, Multi-Entity, Mandanten-Auth, CLI, Laravel-Anbindung) klaren Vorrang.
- **Bewertung:** **Sinnvolle Future-Work-Erweiterung.** Architektonisch anschlussfähig, da Winnow bereits unveränderliche Submissions, `PATCH /override` und event-driven Webhooks besitzt; ein künftiger Endpoint `POST /submissions/{id}/reports` könnte bei Erreichen einer Meldeschwelle eine bestehende Submission zurück in einen Re-Review-Status (neuer `status_ledger`-Eintrag mit `supersede_reason="reported"`) überführen.

### 4.2 Sekundärmechanismen & Scoring-Details aus `design_trees.typ`
| Punkt aus Vorkonzept | Ist-Zustand in Winnow | Einschätzung |
|---|---|---|
| **Messwerkzeug-/App-Faktor** & Aufteilung *absoluter/relativer Plausibilitätsfaktor* (`design_trees.typ`, dort teils noch Platzhalter `…`) | Nicht separat implementiert; die 5 formalisierten Faktoren ($H_n, A_n, T_n, K_n, P_n$) sind vollständig umgesetzt. | **Optional / einfach nachrüstbar:** Jede weitere Heuristik ist durch das Strategy Pattern (`ScoringRule`) ohne Core-Änderung ergänzbar. |
| **Confidence Score als `float` (`0.0–100.0`)** statt gerundetem `int` | Bewusst als `float` gespeichert und übermittelt. | **Bewusst so beibehalten:** Entspricht der stetigen Formel, verhindert Rundungsfehler an Schwellenwerten (`79.6 < 80.0`), hält `sum(weighted_score) == confidence_score` konsistent und überlässt die UI-Rundung dem Client. |
| **Cold-Start-Verhalten von $P_n$ (`std = 0.0` $\Rightarrow$ $P_n = 1{,}0$)** | Bei fehlenden Vergleichsdaten ($\sigma_x = 0$) wird $D_x = 0$ gesetzt (`PlausibilityFactorRule`), sodass volle 30 % Gewichtung gutgeschrieben werden. | **Kritischer Trade-off (Prototyp unverändert belassen):** Verhindert zwar das Henne-Ei-Problem beim Bootstrapping neuer Arten, wirkt aber *optimistisch* statt konservativ — ein hochvertrauenswürdiger Nutzer (`trust_level >= 80`) kann bei einer neuen Art ohne Vergleichsdaten eine unplausible Messung per `auto_approved` durchwinken. **Verbesserungsansätze (Future Work):** konfigurierbarer konservativer `cold_start_score` (z. B. `0.5`, sodass Erstmessungen neuer Arten zwingend in die manuelle Prüfung laufen), dynamische Gewichtsumverteilung auf anwendbare Regeln oder botanische Literatur-Priors pro Art. Im Prototyp wegen Feature-Freeze bewusst unverändert und durch realistische Start-Referenzen im Client-Workflow abgefangen. |
| **Automatische Löschmarkierung** (Baum ohne Messung & ohne Bild) | Nicht in Winnow. | **Gehört bewusst nicht in Winnow:** Betrifft Domänenobjekte (Bäume) ohne Messung → alleinige Zuständigkeit des Client-Systems (*Domain Ownership*, Regel 5). |
| **Bildanalyse, EXIF-GPS-/Zeitstempel-Abgleich, LLM-Kommentar-Analyse, ML-Plausibilität** | Bewusst nicht im Prototyp (nur URLs + Kommentar-Flags auf dem Wire). | **Klassisches Future Work:** Über zusätzliche `ScoringRule`s bzw. asynchrone Worker-Stufen (Phase 2, siehe [`04_risk_analysis.md`](04_risk_analysis.md) R8) sauber erweiterbar. |

---

## 5. Architektonische Weiterentwicklungen gegenüber `design_framework.typ`

In [`design_framework.typ`](../typ/design_framework.typ) war der Validierungs-Microservice ursprünglich noch als überwiegend **synchroner Bewertungsdienst** skizziert, dessen Score-Empfehlung vom Client ausgewertet wird. Während der Entwicklung von Winnow haben sich mehrere bewusste Architektur-Verfeinerungen ergeben, die über das Vorkonzept hinausgehen:

1. **Pivot zur Governance Authority (Sprint 2.5 / 5):** Statt dass jedes Client-Projekt Voting-, Rollen- und Schwellenwertlogik dupliziert, steuert Winnow die Review-Queue (`GET /tasks/available`) und die Stimmenauszählung (`POST /submissions/{id}/votes`) zentral. Der Client wird zum schlanken *Task Client*.
2. **Append-Only Lifecycle-Ledger + Transactional Outbox (Sprint 5 / 6):** Vollständige Revisionssicherheit ohne `UPDATE`s auf Domänen-/Statusdaten (`supersedes`-Rückwärtsverkettung, `SELECT … FOR UPDATE`, `WITH RECURSIVE`-CTE für `trust_delta`) kombiniert mit garantierter asynchroner Webhook-Zustellung (In-Process-`OutboxWorker` mit `FOR UPDATE SKIP LOCKED`, Retry-Schedule + Jitter).
3. **Bewusste Asymmetrie `status_ledger` (verkettet) vs. `submission_votes` (unverkettet):** Das Ledger benötigt `supersedes` für Cross-Submission-Lineage (Edits/Reklassifizierungen über neue `submission_id`s hinweg), CTE-Delta-Buchhaltung und kausale `supersede_reason`s. Votes gehören stets zu einem einzelnen `(submission_id, user_id)`-Paar mit reiner *Latest-Wins*-Semantik über `created_at` — eine zusätzliche Self-FK-Kette brächte dort Komplexität ohne fachlichen Nutzen (siehe [`05_database_design.md`](05_database_design.md)).
4. **Konfigurations-Split Code vs. Datenbank + Operator-CLI (Sprint 6.1–6.3, ADR-DB-012):** Fachliche Validierungs-/Scoring-/Governance-Logik liegt versioniert im Code (`ProjectBuilder` + `EntityConfig`), während operative Zugangsdaten (`api_key`-Hash, `webhook_url`, `is_active`, Slug-Rename) ohne Redeploy per `winnow`-CLI in PostgreSQL verwaltet werden.

---

## 6. Kompakte Zusammenfassung für die Bachelorarbeit

| Thema | Entscheidung im Prototyp | Einordnung für die Arbeit |
|---|---|---|
| **Stufe 3 = Governance** | Vollständig umgesetzt & erweitert | Terminologisches Mapping transparent machen (kein „übersprungener Schritt“). |
| **Streak-Bonus im Live-Ledger** | Domain-Komponente fertig, im Ledger nicht aktiv | **Bewusster Architektur-Trade-off** (exakte CTE-Reversierbarkeit vs. pfadabhängige Kaskaden). |
| **Reviewer- & Reporter-Trust** | Zurückgestellt (nur Submitter-`trust_delta`) | **Future Work** (erfordert `trust_ledger` + Multi-Recipient-Webhooks; Rohdaten bereits vorhanden). |
| **Stufe 5 Community-Reporting** | Zurückgestellt | **Future Work** (eigenes Subsystem; anschlussfähig an `status_ledger` & `PATCH /override`). |
| **Baum-Archivierung / Rollenvergabe** | Beim Client (Laravel) | **Bewusste Systemgrenze** (*Domain Ownership* — kein Anti-Pattern „Distributed Monolith“). |
| **Cold-Start bei $P_n$ (`std = 0` $\Rightarrow$ `1.0`)** | Optimistisches Bootstrapping im Prototyp belassen | **Kritische Würdigung / Future Work:** Konfigurierbarer konservativer `cold_start_score` (z. B. `0.5`) oder botanische Literatur-Priors verhindern unplausible Auto-Approvals bei neuen Arten. |
| **ML / Bildanalyse / LLM-Kommentare** | Zurückgestellt | **Future Work** (direkt über `ScoringRule`-Strategy-Pattern & asynchrone Pipeline integrierbar). |
