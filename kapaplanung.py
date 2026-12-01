import pyodbc

from infraDB_function import CheckFAMat
from model import app, db, Personal, StundenKW, WorkLoad, AuftragInfo, MIN_TEMP_FILE, MAX_TEMP_FILE, ProgrammierListe, Feinplanung
from flask import render_template, redirect, request, Flask, render_template, jsonify, session
import datetime as dt
from datetime import datetime, timedelta
from config import connectionString
from collections import defaultdict
import os
import re
import csv
import json
import uuid


# PmNr-Zuordnung für die fünf Teams.


TEAM_CONFIG = {
    'E-Mobility': ('2440-14', '2450-11', '2440-18', '2440-16'),
    'Kabelkonfektion': ('2440-13', '2440-20'),
    'ESD-Montage': ('2440-12',),
    'Systembaugruppen': (),
    'QS': ('2450-10', '2450-11', '2450-12', '8700-11'),
}

# PmNr, deren Aufträge in der Kapazitätsplanung nicht angezeigt werden.
PMNR_BLACKLIST = ('2440-14', '2450-11', '2440-18', '2440-16', )

# Teilenummern, deren Aufträge in der Kapazitätsplanung nicht angezeigt werden.
TEIL_BLACKLIST = ('NZ_73', 'NZ_60', 'NA_M1', 'Linie_L/S_1', 'NZ_62', 'REPARATUR TE',)

PM_TO_TEAM = {
    pmnr: team
    for team, pmnrs in TEAM_CONFIG.items()
    for pmnr in pmnrs
}

import threading

UNASSIGNED_LABEL = 'Ohne Zuordnung'
PMNR_CONFIG_FILE = os.path.join(os.path.dirname(__file__), 'kapa_pmnr_config.json')
_PMNR_CONFIG_LOCK = threading.Lock()


def _default_pmnr_config():
    """Startwerte aus den bisherigen Konstanten; wird nur einmal angelegt."""
    assignments = {
        pmnr: team
        for team, pmnrs in TEAM_CONFIG.items()
        for pmnr in pmnrs
        if pmnr not in PMNR_BLACKLIST
    }
    return {
        'teams': [{'name': name, 'hidden': False} for name in TEAM_CONFIG],
        'assignments': assignments,
        'blacklist': list(PMNR_BLACKLIST),
        'teil_blacklist': list(TEIL_BLACKLIST),
    }


def _clean_pmnr_config(raw):
    raw = raw if isinstance(raw, dict) else {}
    raw_teams = raw.get('teams')
    if not isinstance(raw_teams, list):
        # Migration: bestehende Dateien ohne Teamliste übernehmen die Startteams.
        raw_teams = [{'name': name, 'hidden': False} for name in TEAM_CONFIG]

    teams = []
    seen = set()
    for item in raw_teams:
        if isinstance(item, str):
            item = {'name': item}
        if not isinstance(item, dict):
            continue
        name = _text(item.get('name'))
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            teams.append({'name': name, 'hidden': bool(item.get('hidden', False))})
    team_names = {team['name'] for team in teams}

    blacklist = []
    for item in raw.get('blacklist') or []:
        text = _pmnr(item)
        if text and text not in blacklist:
            blacklist.append(text)

    assignments = {}
    for pmnr, team in (raw.get('assignments') or {}).items():
        text = _pmnr(pmnr)
        if text and team in team_names and text not in blacklist:
            assignments[text] = team

    # Teil-Blacklist: ohne Eintrag in der Datei gelten die bisherigen Startwerte.
    teil_source = raw.get('teil_blacklist') if isinstance(raw.get('teil_blacklist'), list) else list(TEIL_BLACKLIST)
    teil_blacklist = []
    for item in teil_source:
        text = _text(item)
        if text and text not in teil_blacklist:
            teil_blacklist.append(text)

    return {
        'teams': teams,
        'assignments': assignments,
        'blacklist': blacklist,
        'teil_blacklist': teil_blacklist,
    }


def _write_pmnr_config_unlocked(cfg):
    temporary_file = PMNR_CONFIG_FILE + '.tmp'
    with open(temporary_file, 'w', encoding='utf-8') as handle:
        json.dump(cfg, handle, ensure_ascii=False, indent=2)
    os.replace(temporary_file, PMNR_CONFIG_FILE)


def _read_pmnr_config_unlocked():
    if not os.path.exists(PMNR_CONFIG_FILE):
        cfg = _default_pmnr_config()
        _write_pmnr_config_unlocked(cfg)
        return cfg
    try:
        with open(PMNR_CONFIG_FILE, 'r', encoding='utf-8') as handle:
            raw = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return _default_pmnr_config()
    return _clean_pmnr_config(raw)


def _load_pmnr_config():
    with _PMNR_CONFIG_LOCK:
        return _read_pmnr_config_unlocked()


def _empty_team_loads(columns):
    return {column: {'minutes': 0.0, 'hours': 0.0, 'pmnrs': []} for column in columns}


def _visible_columns(cfg):
    """Sichtbare Teams in Reihenfolge der Konfiguration, danach 'Ohne Zuordnung'."""
    return [team['name'] for team in cfg['teams'] if not team['hidden']] + [UNASSIGNED_LABEL]


def _excluded_pmnrs(cfg):
    """PmNr, die nirgends in der Planung erscheinen: Blacklist und PmNr ausgeblendeter Teams."""
    hidden = {team['name'] for team in cfg['teams'] if team['hidden']}
    excluded = set(cfg['blacklist'])
    excluded.update(pmnr for pmnr, team in cfg['assignments'].items() if team in hidden)
    return excluded


def _team_names(cfg):
    return [team['name'] for team in cfg['teams']]


def _team_for_pmnr(value, cfg):
    """Liefert das Team einer PmNr aus der Admin-Konfiguration (None = ohne Zuordnung)."""
    pmnr_text = _pmnr(value)
    if not pmnr_text:
        return None
    return cfg['assignments'].get(pmnr_text)


def _value(record, *names):
    """Liest ein Feld tolerant aus SQLAlchemy-Objekten oder Dictionaries."""
    if record is None:
        return None
    for name in names:
        if isinstance(record, dict) and name in record:
            return record[name]
        try:
            value = getattr(record, name)
        except (AttributeError, TypeError):
            continue
        if value is not None:
            return value
    return None


def _text(value):
    return '' if value is None else str(value).strip()


def _number(value, default=0.0):
    try:
        if value is None or value == '':
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _pmnr(value):
    return _text(value)


def _normalise_team(value):
    value = _text(value).casefold()
    if not value:
        return None
    aliases = {
        'e mobility': 'E-Mobility',
        'e-mobility': 'E-Mobility',
        'kabel': 'Kabelkonfektion',
        'kabelkonfektion': 'Kabelkonfektion',
        'esd': 'ESD-Montage',
        'esd-montage': 'ESD-Montage',
        'esd baugruppen': 'ESD-Montage',
        'systembaugruppen': 'Systembaugruppen',
        'system baugruppen': 'Systembaugruppen',
    }
    return aliases.get(value)












def _order_info_map(auftrag_info):
    info_by_order = {}
    for info in auftrag_info:
        order_number = _value(info, 'fa_nr', 'FANr', 'Auftrag', 'auftrag')
        if order_number is None:
            continue
        info_by_order[_text(order_number)] = {
            'comment': _text(_value(info, 'fa_bemerk', 'Bemerkung', 'Kommentar')),
            'material_complete': _number(_value(info, 'fa_mat', 'MaterialKomplett')) == 1,
        }
    return info_by_order


def _unique_display_values(*values):
    """Führt mehrere Werte zusammen und entfernt doppelte Anzeigeeinträge."""
    result = []
    for value in values:
        text = _text(value)
        if text and text not in result:
            result.append(text)
    return ', '.join(result)


def _sort_jobs_for_week(jobs):
    """Mischt Aufträge ohne QS nach Team und stellt reine QS-Aufträge ans Ende."""
    team_order = {
        'E-Mobility': 0,
        'Kabelkonfektion': 1,
        'ESD-Montage': 2,
        'Systembaugruppen': 3,
    }

    def sort_key(job):
        active_teams = {
            team for team, load in job.get('TeamLoads', {}).items()
            if load.get('minutes', 0) > 0
        }
        non_qs_teams = active_teams.intersection(team_order)
        has_qs = 'QS' in active_teams
        is_qs_only = has_qs and not non_qs_teams
        is_mixed_without_qs = len(non_qs_teams) > 1
        first_team = min(
            (team_order[team] for team in non_qs_teams),
            default=len(team_order)
        )

        return (
            2 if is_qs_only else 0 if is_mixed_without_qs else 1,
            first_team,
            _text(job.get('Auftrag')),
        )

    return sorted(jobs, key=sort_key)


def _merge_week_jobs(jobs):
    """Fasst gleiche Aufträge innerhalb einer KW zu einer Zeile zusammen."""
    merged = {}

    for index, job in enumerate(jobs):
        order_key = _text(job.get('Auftrag'))
        key = order_key or f'__row_{index}'

        if key not in merged:
            merged[key] = dict(job)
            merged[key]['Arbeitsgaenge'] = [dict(step) for step in job.get('Arbeitsgaenge', [])]
            merged[key]['TeamLoads'] = {
                column: {
                    'minutes': load.get('minutes', 0.0),
                    'hours': load.get('hours', 0.0),
                    'pmnrs': list(load.get('pmnrs', [])),
                }
                for column, load in job.get('TeamLoads', {}).items()
            }
            continue

        target = merged[key]
        target['Mng'] = max(_number(target.get('Mng')), _number(job.get('Mng')))
        target['ZeitMinuten'] += _number(job.get('ZeitMinuten'))
        target['ZeitStunden'] = target['ZeitMinuten'] / 60.0
        target['PmNr'] = _unique_display_values(target.get('PmNr'), job.get('PmNr'))
        for step in job.get('Arbeitsgaenge', []):
            if step not in target.setdefault('Arbeitsgaenge', []):
                target['Arbeitsgaenge'].append(dict(step))
        target['Projekt'] = _unique_display_values(target.get('Projekt'), job.get('Projekt'))
        target['Teil'] = _unique_display_values(target.get('Teil'), job.get('Teil'))
        target['Bez'] = _unique_display_values(target.get('Bez'), job.get('Bez'))
        target['Kommentar'] = _unique_display_values(target.get('Kommentar'), job.get('Kommentar'))
        target['MaterialKomplett'] = bool(target.get('MaterialKomplett')) or bool(job.get('MaterialKomplett'))

        if job.get('Start') is not None and (target.get('Start') is None or job['Start'] < target['Start']):
            target['Start'] = job['Start']
        if job.get('Ende') is not None and (target.get('Ende') is None or job['Ende'] > target['Ende']):
            target['Ende'] = job['Ende']

        for column, source_load in job.get('TeamLoads', {}).items():
            target_load = target['TeamLoads'].setdefault(
                column, {'minutes': 0.0, 'hours': 0.0, 'pmnrs': []}
            )
            target_load['minutes'] += _number(source_load.get('minutes'))
            target_load['hours'] = target_load['minutes'] / 60.0
            target_load['pmnrs'] = list(dict.fromkeys(
                target_load.get('pmnrs', []) + source_load.get('pmnrs', [])
            ))

    return list(merged.values())


def _build_project_groups(jobs, columns, only_projects=None):
    """Baut ausklappbare Projektzeilen aus Projekten mit mindestens zwei FA-Nummern.

    Mit only_projects werden nur diese Projektnummern gruppiert (bewusst gesetzter Haken).
    """
    grouped = {}
    order_keys_by_project = defaultdict(set)

    for job in jobs:
        project = _text(job.get('Projekt'))
        if not project:
            continue
        if only_projects is not None and project not in only_projects:
            continue

        group = grouped.setdefault(project, {
            'Projekt': project,
            'Zustand': job.get('Zustand', ''),
            'AuftragAnzahl': 0,
            'Menge': 0.0,
            'ZeitStunden': 0.0,
            'TeamLoads': _empty_team_loads(columns),
            'jobs': [],
        })
        order_key = _text(job.get('Auftrag'))
        if order_key:
            order_keys_by_project[project].add(order_key)
        group['Menge'] += _number(job.get('Mng'))
        group['ZeitStunden'] += _number(job.get('ZeitMinuten')) / 60.0
        group['jobs'].append(job)

        for column, source_load in job.get('TeamLoads', {}).items():
            target_load = group['TeamLoads'][column]
            target_load['minutes'] += _number(source_load.get('minutes'))
            target_load['hours'] = target_load['minutes'] / 60.0
            target_load['pmnrs'] = list(dict.fromkeys(
                target_load['pmnrs'] + source_load.get('pmnrs', [])
            ))

    # Bei gesetztem Projekthaken wird das Projekt immer als Ganzes geplant, auch mit nur einem FA je Woche.
    min_fas = 1 if only_projects is not None else 2
    result = []
    for project, group in grouped.items():
        group['AuftragAnzahl'] = len(order_keys_by_project[project])
        if group['AuftragAnzahl'] >= min_fas:
            result.append(group)
    return result


def _plan_key(auftrag, proj, project_modes):
    """Schlüssel der Feinplanung: Projekt bei gesetztem Haken, sonst der FA."""
    project = _text(proj)
    if project and project in project_modes:
        return PROJECT_KEY_PREFIX + project
    return _text(auftrag)


def _attach_fein_keys(jobs, project_modes):
    """Feinplanungs-Schlüssel für Zeilen gesetzter Projekte: Button öffnet die Projektplanung."""
    for job in jobs:
        project = _text(job.get('Projekt'))
        if project and project in project_modes:
            job['FeinKey'] = PROJECT_KEY_PREFIX + project
    return jobs


from html import escape as _html_escape, unescape as _html_unescape

_COMMENT_TAG_RE = re.compile(r'<(/?)([a-zA-Z]+)([^<>]*)>')
_COMMENT_TAG_MAP = {'strong': 'b', 'em': 'i', 'strike': 's', 'del': 's'}
_COMMENT_ALLOWED = {'b', 'i', 'u', 's', 'br', 'font'}
_COMMENT_MAX_CHARS = 2000


def _comment_text(segment):
    segment = _html_unescape(segment).replace('\u00a0', ' ')
    return _html_escape(segment, quote=True).replace('\r\n', '\n').replace('\n', '<br>')


def sanitize_comment_html(value):
    """Bereinigt eine Bemerkung auf eine kleine Whitelist: b, i, u, s, br, font[color]."""
    text = _text(value)
    if not text:
        return ''
    if not re.search(r'<[a-zA-Z/]', text):
        # Alte Bemerkungen mit **fett**, __kursiv__ und Zeilenumbrüchen
        result = _comment_text(text)
        result = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', result, flags=re.S)
        result = re.sub(r'__(.+?)__', r'<i>\1</i>', result, flags=re.S)
    else:
        out = []
        pos = 0
        for match in _COMMENT_TAG_RE.finditer(text):
            out.append(_comment_text(text[pos:match.start()]))
            pos = match.end()
            closing = match.group(1) == '/'
            name = match.group(2).lower()
            attrs = match.group(3) or ''
            name = _COMMENT_TAG_MAP.get(name, name)
            if name in ('div', 'p'):
                # Blockelemente aus dem Editor werden zu Zeilenumbrüchen
                if not closing and out and not out[-1].endswith('<br>'):
                    out.append('<br>')
                continue
            if name not in _COMMENT_ALLOWED:
                continue
            if name == 'br':
                out.append('<br>')
            elif name == 'font':
                if closing:
                    out.append('</font>')
                else:
                    color = re.search(r'color\s*=\s*["\']?(#[0-9a-fA-F]{6})', attrs)
                    out.append('<font color="%s">' % color.group(1).lower() if color else '<font>')
            else:
                out.append('</%s>' % name if closing else '<%s>' % name)
        out.append(_comment_text(text[pos:]))
        result = ''.join(out)
    return re.sub(r'(<br>\s*)+$', '', result).strip()


def comment_plain_length(comment_html):
    plain = re.sub(r'<br>', '\n', comment_html)
    plain = re.sub(r'<[^>]+>', '', plain)
    return len(_html_unescape(plain))


def format_comment_html(value):
    """Jinja-Filter: gibt eine bereinigte Bemerkung als HTML aus."""
    from markupsafe import Markup
    return Markup(sanitize_comment_html(value))


app.jinja_env.filters['fmt_comment'] = format_comment_html


def build_week_plan(records, auftrag_info, week_keys, gruppe=None):
    """Baut eine Wochenplanung mit einer Zeile je Auftrag und Kalenderwoche.

    Gibt es für FA und PmNr eine Feinplanung, zählen genau deren Stunden je KW.
    Ohne Feinplanung wird die Auftragszeit gleichmäßig auf die Ecktermin-KWs verteilt.
    """
    cfg = _load_pmnr_config()
    columns = _visible_columns(cfg)
    excluded = _excluded_pmnrs(cfg)
    info_by_order = _order_info_map(auftrag_info)
    fine_map = _load_feinplanung_map()
    project_store = _load_project_store()
    project_modes = project_store['projects']
    project_comments = project_store['comments']
    project_fas = defaultdict(set)
    grouped = defaultdict(list)

    prepared = []
    zeit_totals = defaultdict(float)
    for rec in records:
        zustand, auftrag, teil, bez, mng, start_term, end_term, zeit, pmnr, proj, _ = rec
        pmnr_text = _pmnr(pmnr)
        if pmnr_text in excluded:
            continue
        if start_term is None or not hasattr(start_term, 'isocalendar'):
            continue
        if _text(proj) in project_modes:
            # Projekt wird gemeinsam geplant: alle FA des Projekts laufen unter einem Schlüssel.
            project_fas[_text(proj)].add(_text(auftrag))
        prepared.append((zustand, auftrag, teil, bez, mng, start_term, end_term, zeit, pmnr_text, proj))
        zeit_totals[(_plan_key(auftrag, proj, project_modes), pmnr_text)] += _number(zeit)

    # Projekte mit gesetztem Haken werden über die Projekt-Ecktermine verteilt:
    # frühester Start bis spätestes Ende aller FA des Projekts.
    project_bounds = {}
    for item in prepared:
        project_text = _text(item[9])
        if project_text in project_modes:
            item_start = item[5]
            item_end = item[6] if item[6] is not None and hasattr(item[6], 'isocalendar') else item[5]
            low, high = project_bounds.get(project_text, (item_start, item_end))
            project_bounds[project_text] = (min(low, item_start), max(high, item_end))
    if project_bounds:
        prepared = [
            (item[0], item[1], item[2], item[3], item[4],
             project_bounds[_text(item[9])][0], project_bounds[_text(item[9])][1],
             item[7], item[8], item[9])
            if _text(item[9]) in project_bounds else item
            for item in prepared
        ]

    # Splittung gilt je Auftrag (FA) über alle PmNr: Wochen mit Last je FA sammeln.
    fa_weeks = defaultdict(set)
    for zustand, auftrag, teil, bez, mng, start_term, end_term, zeit, pmnr_text, proj in prepared:
        fa_key = _text(auftrag)
        fine_entry = fine_map.get((_plan_key(auftrag, proj, project_modes), pmnr_text))
        if fine_entry is not None:
            fa_weeks[fa_key].update(k for k, v in fine_entry.items() if v > 0)
        else:
            span_end = end_term if end_term is not None and hasattr(end_term, 'isocalendar') else start_term
            fa_weeks[fa_key].update(_iso_weeks_between(start_term, span_end))

    for zustand, auftrag, teil, bez, mng, start_term, end_term, zeit, pmnr_text, proj in prepared:
        end_value = end_term if end_term is not None and hasattr(end_term, 'isocalendar') else start_term
        start_monday = start_term - timedelta(days=start_term.weekday())
        end_monday = end_value - timedelta(days=end_value.weekday())
        start_week_key = (int(start_monday.isocalendar()[0]), int(start_monday.isocalendar()[1]))
        end_week_key = (int(end_monday.isocalendar()[0]), int(end_monday.isocalendar()[1]))
        total_planned_weeks = max(1, ((end_monday - start_monday).days // 7) + 1)
        visible_week_keys = [
            candidate_key for candidate_key in week_keys
            if start_week_key <= candidate_key <= end_week_key
        ]
        if not visible_week_keys:
            continue

        order_key = _text(auftrag)
        info = info_by_order.get(order_key, {})
        minutes = _number(zeit)
        weekly_minutes = minutes / total_planned_weeks
        team = _team_for_pmnr(pmnr_text, cfg)
        column = team if team in columns else UNASSIGNED_LABEL
        fine = fine_map.get((_plan_key(auftrag, proj, project_modes), pmnr_text))
        # Bei Feinplanung zählen nur KWs mit Stunden > 0 (in chronologischer Reihenfolge).
        planned_weeks = sorted(k for k, v in fine.items() if v > 0) if fine is not None else None
        fa_week_list = sorted(fa_weeks[order_key])

        for current_week_key in visible_week_keys:
            if fine is not None:
                if current_week_key not in planned_weeks:
                    continue
                # Feinplanung: Stunden der KW auf die Positionen des FA/PmNr anteilig verteilen.
                total_minutes = zeit_totals.get((_plan_key(auftrag, proj, project_modes), pmnr_text), 0.0)
                share = (minutes / total_minutes) if total_minutes > 0 else 0.0
                week_minutes = fine.get(current_week_key, 0.0) * 60.0 * share
                if week_minutes <= 0:
                    continue
            else:
                week_minutes = weekly_minutes

            current_monday = datetime.fromisocalendar(current_week_key[0], current_week_key[1], 1)
            week_position = ((current_monday - start_monday).days // 7) + 1
            # Badge 1/2, 2/2 ... richtet sich nach allen Wochen des Auftrags über alle PmNr.
            if current_week_key in fa_week_list:
                display_position = fa_week_list.index(current_week_key) + 1
            else:
                display_position = week_position
            display_total = max(len(fa_week_list), 1)
            team_loads = _empty_team_loads(columns)
            team_loads[column] = {
                'minutes': week_minutes,
                'hours': week_minutes / 60.0,
                'pmnrs': [pmnr_text] if pmnr_text else [],
            }

            grouped[current_week_key].append({
                'Zustand': _text(zustand),
                'Arbeitsgaenge': [{'zustand': _text(zustand), 'pmnr': pmnr_text}],
                'Auftrag': auftrag,
                'Projekt': _text(proj),
                'Teil': _text(teil),
                'Bez': _text(bez),
                'Mng': _number(mng),
                'Start': start_term,
                'Ende': end_value,
                'ZeitMinuten': week_minutes,
                'ZeitStunden': week_minutes / 60.0,
                'PmNr': pmnr_text,
                'Team': column,
                'Typ': 'Start',
                'Wochenindex': display_position,
                'Wochenanzahl': display_total,
                'TeamLoads': team_loads,
                'Kommentar': info.get('comment', ''),
                'MaterialKomplett': info.get('material_complete', False),
            })

    plan = []
    for year, week in week_keys:
        key = (year, week)
        jobs = sorted(
            grouped.get(key, []),
            key=lambda item: (
                item['Start'],
                _text(item['Auftrag']),
                _text(item['PmNr'])
            )
        )
        jobs = _merge_week_jobs(jobs)
        jobs = _sort_jobs_for_week(jobs)
        jobs = _attach_fein_keys(jobs, project_modes)

        load_by_column = {column: 0.0 for column in columns}
        for job in jobs:
            for column, load in job['TeamLoads'].items():
                load_by_column[column] += load['minutes']

        week_start = datetime.fromisocalendar(year, week, 1)
        week_end = week_start + timedelta(days=6)
        # Projektzeilen entstehen nur für bewusst gesetzte Projekte (ausklappbar).
        summary_groups = _build_project_groups(jobs, columns, project_modes)
        summary_project_numbers = {
            _text(group.get('Projekt')) for group in summary_groups
        }
        normal_jobs = [
            job for job in jobs
            if not _text(job.get('Projekt'))
            or _text(job.get('Projekt')) not in summary_project_numbers
        ]

        plan.append({
            'year': year,
            'week': week,
            'label': f'KW {week:02d}',
            'date_range': f'{week_start:%d.%m.} - {week_end:%d.%m.%Y}',
            'jobs': jobs,
            'unassigned_hours': load_by_column.get(UNASSIGNED_LABEL, 0.0) / 60.0,
            'team_hours': {column: load_by_column.get(column, 0.0) / 60.0 for column in columns},
            'project_groups': summary_groups,
            'normal_jobs': normal_jobs,
            'is_backlog': False,
        })

    # Nur die vergangene Woche bleibt normal; ältere Wochen werden zu einem Rückstand-Block zusammengefasst.
    # Aufträge mit Teilen in der aktuellen Woche oder Zukunft gehören nicht in den Rückstand.
    def _entry_fields(entry_jobs):
        load = {column: 0.0 for column in columns}
        for job in entry_jobs:
            for column, item in job['TeamLoads'].items():
                load[column] += item['minutes']
        groups = _build_project_groups(entry_jobs, columns, project_modes)
        numbers = {_text(group.get('Projekt')) for group in groups}
        normal = [
            job for job in entry_jobs
            if not _text(job.get('Projekt')) or _text(job.get('Projekt')) not in numbers
        ]
        return {
            'jobs': entry_jobs,
            'unassigned_hours': load.get(UNASSIGNED_LABEL, 0.0) / 60.0,
            'team_hours': {column: load.get(column, 0.0) / 60.0 for column in columns},
            'project_groups': groups,
            'normal_jobs': normal,
        }

    today = datetime.now().date()
    cur_year, cur_week, _ = today.isocalendar()
    current_key = (cur_year, cur_week)
    last_week_monday = today - timedelta(days=today.weekday()) - timedelta(days=7)
    last_iso_year, last_iso_week, _ = last_week_monday.isocalendar()
    cutoff = (last_iso_year, last_iso_week)

    # Auftragsnummern, die in aktueller Woche oder Zukunft noch Teile haben
    ongoing_fas = set()
    for entry in plan:
        if (entry['year'], entry['week']) >= current_key:
            for job in entry['jobs']:
                ongoing_fas.add(_text(job['Auftrag']))

    older = [entry for entry in plan if (entry['year'], entry['week']) < cutoff]
    if older:
        plan = [entry for entry in plan if (entry['year'], entry['week']) >= cutoff]
        backlog_jobs = []
        ongoing_older_jobs = []
        for entry in older:
            for job in entry['jobs']:
                if _text(job['Auftrag']) in ongoing_fas:
                    ongoing_older_jobs.append(job)
                else:
                    backlog_jobs.append(job)

        # Teile laufender Aufträge aus älteren Wochen bleiben in der vergangenen Woche sichtbar
        last_entry = next(
            (entry for entry in plan if (entry['year'], entry['week']) == cutoff),
            None,
        )
        if last_entry is not None and ongoing_older_jobs:
            merged_last = _sort_jobs_for_week(
                _merge_week_jobs(last_entry['jobs'] + ongoing_older_jobs)
            )
            last_entry.update(_entry_fields(merged_last))
        elif ongoing_older_jobs:
            backlog_jobs.extend(ongoing_older_jobs)

        if backlog_jobs:
            backlog_jobs = _sort_jobs_for_week(_merge_week_jobs(backlog_jobs))
            backlog_entry = {
                'year': last_iso_year,
                'week': last_iso_week,
                'label': f'Rückstand vor KW {last_iso_week:02d}',
                'date_range': '',
                'is_backlog': True,
            }
            backlog_entry.update(_entry_fields(backlog_jobs))
            plan.insert(0, backlog_entry)
    # Anzahl der FA je Projektnummer über den angezeigten Zeitraum, für die Anzeige "(n FAs)".
    fa_per_project = defaultdict(set)
    for entry in plan:
        for job in entry['jobs']:
            project = _text(job.get('Projekt'))
            if project:
                fa_per_project[project].add(_text(job.get('Auftrag')))
    for entry in plan:
        for job in entry['jobs']:
            project = _text(job.get('Projekt'))
            job['ProjektAnzahl'] = len(fa_per_project.get(project, ())) if project else 0

    # PmNr, die in der Tabelle je FA bzw. Projekt erscheinen: begrenzen das Feinplanungs-Fenster.
    pmnr_map = defaultdict(set)
    for entry in plan:
        for job in entry['jobs']:
            key = _text(job.get('FeinKey')) or _text(job.get('Auftrag'))
            for load in job.get('TeamLoads', {}).values():
                pmnr_map[key].update(load.get('pmnrs', []))
    for entry in plan:
        for job in entry['jobs']:
            key = _text(job.get('FeinKey')) or _text(job.get('Auftrag'))
            job['PmNrAlle'] = sorted(pmnr_map.get(key, ()))
        for group in entry['project_groups']:
            group['PmNrAlle'] = sorted(pmnr_map.get(PROJECT_KEY_PREFIX + _text(group.get('Projekt')), ()))

    # Projektzeilen: Gesamtzahl der FA und Splittung über alle Wochen mit Last des Projekts.
    project_weeks = {}
    for project, fa_set in project_fas.items():
        weeks_set = set()
        for fa in fa_set:
            weeks_set.update(fa_weeks.get(fa, set()))
        project_weeks[project] = sorted(weeks_set)
    project_totals = _load_project_fa_counts(sorted(project_fas.keys()), gruppe)
    open_fas = _load_project_open_fas(sorted(project_fas.keys()), gruppe)
    project_texts = _load_project_texts(sorted(project_fas.keys()))
    for entry in plan:
        for group in entry['project_groups']:
            project = _text(group.get('Projekt'))
            group['ProjektBezeichnung'] = project_texts.get(project, '')
            group['FaGesamt'] = project_totals.get(project, group.get('AuftragAnzahl', 0))
            group['ProjektKommentar'] = project_comments.get(project, '')
            weeks_list = project_weeks.get(project, [])
            week_key = (entry['year'], entry['week'])
            if not entry.get('is_backlog') and week_key in weeks_list:
                group['Wochenindex'] = weeks_list.index(week_key) + 1
                group['Wochenanzahl'] = len(weeks_list)

            # Unter der Projektzeile alle offenen FA, auch ohne Planstunden in dieser Woche.
            present = {_text(job.get('Auftrag')): job for job in group['jobs']}
            children = []
            known = set()
            for fa in open_fas.get(project, []):
                known.add(fa['auftrag'])
                job = present.get(fa['auftrag'])
                if job is None:
                    fa_info = info_by_order.get(fa['auftrag'], {})
                    job = {
                        'Zustand': fa['zustand'],
                        'Auftrag': fa['auftrag'],
                        'Projekt': project,
                        'Teil': fa['teil'],
                        'Bez': fa['bez'],
                        'Mng': fa['mng'],
                        'Start': None,
                        'Ende': None,
                        'ZeitMinuten': 0.0,
                        'ZeitStunden': 0.0,
                        'PmNr': '',
                        'Team': '',
                        'Typ': 'Start',
                        'Wochenindex': 1,
                        'Wochenanzahl': 1,
                        'TeamLoads': _empty_team_loads(columns),
                        'Kommentar': fa_info.get('comment', ''),
                        'MaterialKomplett': fa_info.get('material_complete', False),
                        'PmNrAlle': [],
                        'Arbeitsgaenge': list(fa.get('steps', [])),
                        'ProjektAnzahl': len(open_fas.get(project, [])),
                    }
                children.append(job)
            for job in group['jobs']:
                if _text(job.get('Auftrag')) not in known:
                    children.append(job)
            group['jobs'] = children
    for entry in plan:
        for job in entry['jobs']:
            job['Arbeitsgaenge'] = sorted(
                job.get('Arbeitsgaenge', []), key=lambda step: (step['pmnr'], step['zustand'])
            )
    return plan


@app.route('/update_kapa_remark', methods=['POST'])
def update_kapa_remark():
    """Speichert die zentrale Bemerkung eines Fertigungsauftrags."""
    data = request.get_json(silent=True) or {}
    fa_nr = _text(data.get('fa_nr'))
    comment = sanitize_comment_html(data.get('comment'))

    if not fa_nr:
        return jsonify({'success': False, 'error': 'Keine FA-Nummer angegeben.'}), 400

    if comment_plain_length(comment) > _COMMENT_MAX_CHARS:
        return jsonify({'success': False, 'error': 'Die Bemerkung darf maximal 2000 Zeichen enthalten.'}), 400

    info = AuftragInfo.query.filter_by(fa_nr=fa_nr).first()
    if info is None:
        info = AuftragInfo(fa_nr=fa_nr, fa_bemerk=comment, fa_mat=0)
        db.session.add(info)
    else:
        info.fa_bemerk = comment

    db.session.commit()
    return jsonify({'success': True, 'comment': comment})


def get_planning_weeks(reference_date=None, before=6, after=6):
    reference_date = reference_date or datetime.now()
    monday = reference_date - timedelta(days=reference_date.weekday())
    weeks = []
    for offset in range(-before, after + 1):
        date_value = monday + timedelta(weeks=offset)
        iso = date_value.isocalendar()
        weeks.append((int(iso[0]), int(iso[1])))
    return weeks


def getJobs_weekly(Gruppe, ZustandMin, ZustandMax, DateMin, DateMax):
    with app.app_context():
        pmnr_cfg = _load_pmnr_config()
        excluded = sorted(_excluded_pmnrs(pmnr_cfg))
        teil_blacklist = list(pmnr_cfg['teil_blacklist'])
        params = [Gruppe, ZustandMin, ZustandMax]

        blacklist_clause = ''
        if excluded:
            placeholders = ', '.join('?' for _ in excluded)
            blacklist_clause = f'AND FAPOS.PmNr NOT IN ({placeholders})'
            params.extend(excluded)

        teil_clause = ''
        if teil_blacklist:
            teil_placeholders = ', '.join('?' for _ in teil_blacklist)
            teil_clause = f'AND FAPOS.Teil NOT IN ({teil_placeholders})'
            params.extend(teil_blacklist)
        params.extend([DateMin, DateMax])

        sql_query = f"""
            SELECT
                FAPOS.Zustand,
                FAPOS.Auftrag,
                FAPOS.Teil,
                TEILE.Bez,
                FAPOS.Mng,
                FAPOS.StartTermPlan,
                FAPOS.EndTermPlan,
                FAPOS.Zeit,
                FAPOS.PmNr,
                COALESCE(CONVERT(varchar(100), FAPOS.Proj), '') AS Projektnummer,
                DATEPART(ISO_WEEK, FAPOS.StartTermPlan) AS Kalenderwoche
            FROM INFRADB.dbo.FAPOS AS FAPOS
            JOIN INFRADB.dbo.TEILE AS TEILE ON FAPOS.Teil = TEILE.Teil
            JOIN INFRADB.dbo.ARBPLATZ AS ARBPLATZ ON FAPOS.PmNr = ARBPLATZ.PmNr
            WHERE TEILE.Gruppe = ?
              AND FAPOS.Zustand BETWEEN ? AND ?
              AND FAPOS.Typ = 'A'
              AND FAPOS.Stat <> 'E'
              {blacklist_clause}
              {teil_clause}
              AND FAPOS.EndTermPlan >= ?
              AND FAPOS.StartTermPlan < ?
            ORDER BY FAPOS.StartTermPlan, FAPOS.Auftrag
        """
        conn = pyodbc.connect(connectionString)
        try:
            cursor = conn.cursor()
            cursor.execute(sql_query, tuple(params))
            return cursor.fetchall()
        finally:
            conn.close()





def getJobs_legacy(Gruppe, ZustandMin, ZustandMax, DateMin, DateMax):
    with app.app_context():
        conn = pyodbc.connect(connectionString)
        SQL_QUERY = f"""
            SELECT 
                FAPOS.Zustand,              -- STAT
                FAPOS.Auftrag,              -- FA-Nummer
                FAPOS.Teil,                 -- GREIPL-Nr
                TEILE.Bez,                  -- Bezeichnung
                FAPOS.Mng,                  -- Menge
                FAPOS.StartTermPlan,        -- Start
                FAPOS.EndTermPlan,          -- Ende
                FAPOS.Zeit,                 -- Produktionszeit (Minuten)
                FAPOS.PmNr,                 -- Arbeitsplatz
                DATEPART(WEEK, FAPOS.StartTermPlan) AS Kalenderwoche
            FROM 
                INFRADB.dbo.FAPOS FAPOS
            JOIN 
                INFRADB.dbo.TEILE TEILE ON FAPOS.Teil = TEILE.Teil
            JOIN 
                INFRADB.dbo.ARBPLATZ ARBPLATZ ON FAPOS.PmNr = ARBPLATZ.PmNr
            WHERE
                TEILE.Gruppe = '{Gruppe}' 
                AND FAPOS.Zustand BETWEEN '{ZustandMin}' AND '{ZustandMax}' 
                AND FAPOS.Typ = 'A'
                AND FAPOS.Stat != 'E'
                AND FAPOS.StartTermPlan > '{DateMin}' 
                AND FAPOS.StartTermPlan < '{DateMax}'
        """
        cursor = conn.cursor()
        cursor.execute(SQL_QUERY)
        records = cursor.fetchall()
        return records


def group_FA_by_week(records):
    grouped_jobs = defaultdict(list)

    for rec in records:
        zustand, auftrag, teil, bez, mng, start_term, end_term, zeit, pmnr, kw = rec

        # Für Startdatum ISO-Jahr und ISO-KW verwenden
        iso_start_year, iso_start_week, _ = start_term.isocalendar()

        start_job = {
            'Zustand': zustand,
            'Auftrag': auftrag,
            'Teil': teil,
            'Bez': bez,
            'Mng': float(mng),
            'Datum': start_term,
            'Typ': 'Start',
            'Zeit': float(zeit) if zeit else 0.0,
            'PmNr': pmnr,
            'Kalenderwoche': iso_start_week
        }
        grouped_jobs[(iso_start_year, iso_start_week)].append(start_job)

        # Für Enddatum ISO-Jahr und ISO-KW verwenden, falls vorhanden
        if end_term:
            iso_end_year, iso_end_week, _ = end_term.isocalendar()
            end_job = {
                'Zustand': zustand,
                'Auftrag': auftrag,
                'Teil': teil,
                'Bez': bez,
                'Mng': float(mng),
                'Datum': end_term,
                'Typ': 'Ende',
                'Zeit': float(zeit) if zeit else 0.0,
                'PmNr': pmnr,
                'Kalenderwoche': iso_end_week
            }
            grouped_jobs[(iso_end_year, iso_end_week)].append(end_job)

    # Sortiere die Einträge in jedem Jahr/Woche nach Auftrag und Typ (Start vor Ende)
    for key in grouped_jobs:
        grouped_jobs[key].sort(key=lambda j: (j['Auftrag'], 0 if j['Typ'] == 'Start' else 1))

    return dict(sorted(grouped_jobs.items()))


def GetFAMat(FANR, ZustandMin, ZustandMax):
    with app.app_context():
        conn = pyodbc.connect(connectionString)
        SQL_QUERY = f"""
            SELECT 
                FAPOS.Auftrag,
                FAPOS.Zustand,              
                FAPOS.Teil,                 
                TEILE.Bez,                  
                FAPOS.MngRest
            FROM INFRADB.dbo.FAPOS FAPOS
            JOIN INFRADB.dbo.TEILE TEILE ON FAPOS.Teil = TEILE.Teil
            LEFT JOIN (
                SELECT 
                    Teil, 
                    COALESCE(SUM(CASE WHEN Lag != 'N' THEN Mng ELSE 0 END), 0) AS BestandSumme
                FROM INFRADB.dbo.LAGPLBST
                GROUP BY Teil
            ) LAGPLBST_SUM ON FAPOS.Teil = LAGPLBST_SUM.Teil
            WHERE
                FAPOS.Auftrag = '{FANR}'
                AND FAPOS.Zustand BETWEEN {ZustandMin} AND {ZustandMax}
                AND FAPOS.Typ = 'M'
                AND FAPOS.Stat != 'E'
                AND (FAPOS.MngRest IS NULL OR COALESCE(LAGPLBST_SUM.BestandSumme, 0) < FAPOS.MngRest)
        """
        cursor = conn.cursor()
        cursor.execute(SQL_QUERY)
        records = cursor.fetchall()
        return records




# Teamleiterverwaltung: bewusst als einfache Serverdatei umgesetzt, da aktuell
# keine eigene Datenbank für Mitarbeiter und Anwesenheiten vorhanden ist.
TEAMLEITER_TEAMS = ('E-Mobility', 'Kabelkonfektion', 'ESD-Montage', 'Systembaugruppen')
TEAMLEITER_DATA_FILE = os.path.join(os.path.dirname(__file__), 'teamleiter_kapa.json')
TEAMLEITER_ABSENCE_RATE = 0.10
_TEAMLEITER_DATA_LOCK = threading.Lock()

# Initialer Mitarbeiterstamm für die Teamleiterseite. Die Einträge werden nur
# bei einer noch leeren Datenbasis angelegt und danach normal weiter gepflegt.
TEAMLEITER_INITIAL_KABELKONFEKTION = (
    ('400', 'Friedl Brigitte', 40),
    ('403', 'Hauer Michaela', 40),
    ('480', 'Moser Siglinde', 25),
    ('571', 'Rothbauer Andrea', 20),
    ('779', 'Ertl Melanie', 24),
    ('844', 'Frank Eva-Maria', 34),
    ('845', 'Grübl Sabrina', 40),
    ('1007', 'Zettl Silke', 40),
    ('1031', 'Hopfinger Britta', 34),
    ('1056', 'Stadler Maria Elisabeth', 24),
    ('1067', 'Greova Milena', 40),
    ('1098', 'Edbauer Silvia', 40),
    ('1179', 'Schwankl Nadine', 40),
    ('1181', 'Niepel Silke', 40),
    ('1182', 'Kurzböck-Balda Christine', 20),
    ('1265', 'Müller Ivonne', 40),
    ('1271', 'Greipl Daniela', 20),
    ('1276', 'Lebedová Vlasta', 40),
)


def _teamleiter_default_data():
    return {'employees': [], 'attendance': {}, 'checkins': {}, 'daily_checkins': {}, 'bookings': {}, 'settings': {'absence_rate': TEAMLEITER_ABSENCE_RATE}}


def _teamleiter_initial_employees():
    return [
        {
            'id': personnel_number,
            'personnel_number': personnel_number,
            'name': name,
            'team': 'Kabelkonfektion',
            'weekly_hours': weekly_hours,
            'active': True,
        }
        for personnel_number, name, weekly_hours in TEAMLEITER_INITIAL_KABELKONFEKTION
    ]


def _load_teamleiter_data():
    try:
        with open(TEAMLEITER_DATA_FILE, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        data = _teamleiter_default_data()
    defaults = _teamleiter_default_data()
    defaults.update(data if isinstance(data, dict) else {})
    defaults.setdefault('employees', [])
    defaults.setdefault('attendance', {})
    defaults.setdefault('checkins', {})
    defaults.setdefault('daily_checkins', {})
    defaults.setdefault('bookings', {})
    defaults.setdefault('settings', {})
    defaults['settings'].setdefault('absence_rate', TEAMLEITER_ABSENCE_RATE)

    # Die Beispieldaten werden ergänzt, falls sie noch nicht vorhanden sind.
    # Bereits gepflegte Mitarbeiter und Anwesenheiten bleiben unverändert.
    existing_numbers = {
        str(item.get('personnel_number', ''))
        for item in defaults['employees']
    }
    missing_initial = [
        employee for employee in _teamleiter_initial_employees()
        if employee['personnel_number'] not in existing_numbers
    ]
    if missing_initial:
        defaults['employees'].extend(missing_initial)
        _save_teamleiter_data(defaults)
    return defaults


def _save_teamleiter_data(data):
    temporary_file = TEAMLEITER_DATA_FILE + '.tmp'
    with open(temporary_file, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(temporary_file, TEAMLEITER_DATA_FILE)


def _teamleiter_week_key(year, week):
    return f'{int(year)}-KW-{int(week):02d}'


def _teamleiter_parse_week(value):
    text = _text(value).upper().replace(' ', '')
    try:
        if '-KW-' in text:
            year, week = text.split('-KW-')
        elif 'KW' in text:
            year, week = text.split('KW', 1)
            year = year.rstrip('-')
        else:
            return None
        return int(year), int(week)
    except (TypeError, ValueError):
        return None


def _teamleiter_is_current_week(year, week):
    current_iso = datetime.now().isocalendar()
    return (int(year), int(week)) == (int(current_iso[0]), int(current_iso[1]))


def _teamleiter_employee_worked_hours(data, employee, week_key):
    """Geleistete Stunden eines Mitarbeiters in einer KW laut Anwesenheit.

    Gleiche Logik wie in der Kapazitätsberechnung: ohne Eintrag gelten die
    vollen Wochenstunden, Urlaub/Krank zählen nur gepflegte Teilstunden.
    """
    weekly_hours = max(0.0, _number(employee.get('weekly_hours')))
    entry = data.get('attendance', {}).get(week_key, {}).get(str(employee.get('id')), {})
    status = _text(entry.get('status')).casefold()
    if status == 'anwesend':
        worked_hours = _number(entry.get('hours'), weekly_hours)
    elif status in {'urlaub', 'krank'}:
        worked_hours = _number(entry.get('hours'), 0.0)
    elif status in {'schulung', 'sonstiges'}:
        worked_hours = 0.0
    else:
        worked_hours = weekly_hours
    return min(max(worked_hours, 0.0), weekly_hours)


def _teamleiter_capacity(data, year, week):
    key = _teamleiter_week_key(year, week)
    result = {team: {'gross': 0.0, 'worked': 0.0, 'absence': 0.0, 'available': 0.0} for team in TEAMLEITER_TEAMS}
    absence_rate = _number(data.get('settings', {}).get('absence_rate'), TEAMLEITER_ABSENCE_RATE)
    absence_rate = min(max(absence_rate, 0.0), 1.0)

    for employee in data.get('employees', []):
        if not employee.get('active', True):
            continue
        team = employee.get('team')
        if team not in result:
            continue

        weekly_hours = max(0.0, _number(employee.get('weekly_hours')))
        # Bei Anwesenheit können die tatsächlich geleisteten Stunden gepflegt
        # werden. Der Wert 0 ist ausdrücklich gültig. Bei Urlaub/Krank bleiben
        # ebenfalls Teilstunden möglich.
        worked_hours = _teamleiter_employee_worked_hours(data, employee, key)

        absence_hours = weekly_hours - worked_hours
        result[team]['gross'] += weekly_hours
        result[team]['worked'] += worked_hours
        result[team]['absence'] += absence_hours
        result[team]['available'] += worked_hours * (1.0 - absence_rate)

    return result


def _teamleiter_daily_key(value=None):
    value = value or datetime.now().date()
    if isinstance(value, datetime):
        value = value.date()
    return value.isoformat()


def _teamleiter_date_for_weekday(year, week, weekday):
    return dt.date.fromisocalendar(int(year), int(week), int(weekday))


def _teamleiter_daily_entry(data, date_value, team):
    """Liest eine Tagesmeldung robust aus der täglichen Datenstruktur.

    Neue Meldungen liegen unter daily_checkins[datum][team]['checkin'].
    Die flache Form und die alte Wochenstruktur bleiben als Rückfall erhalten.
    """
    date_key = _teamleiter_daily_key(date_value)
    daily_team_entry = data.get('daily_checkins', {}).get(date_key, {}).get(team, {}) or {}
    entry = daily_team_entry.get('checkin') if isinstance(daily_team_entry, dict) else None
    if isinstance(entry, dict):
        return entry
    if isinstance(daily_team_entry, dict) and daily_team_entry.get('checked_at'):
        return daily_team_entry
    return {}


def _teamleiter_latest_report(data, year, week, team):
    """Liefert die letzte Tagesmeldung innerhalb der ausgewählten KW."""
    latest = None
    for date_key in data.get('daily_checkins', {}):
        try:
            report_date = dt.date.fromisoformat(str(date_key))
        except (TypeError, ValueError):
            continue
        iso = report_date.isocalendar()
        if (int(iso[0]), int(iso[1])) != (int(year), int(week)):
            continue
        entry = _teamleiter_daily_entry(data, report_date, team)
        if entry.get('checked_at') and (latest is None or report_date > latest['date']):
            latest = {'date': report_date, 'entry': entry}

    # Rückfall für bereits vorhandene Meldungen aus der alten Wochenstruktur.
    legacy_entries = data.get('checkins', {}).get(_teamleiter_week_key(year, week), {}).get(team, {}) or {}
    for day_number, day_name in ((1, 'monday'), (3, 'wednesday')):
        entry = legacy_entries.get(day_name) or {}
        if not entry.get('checked_at'):
            continue
        report_date = _teamleiter_date_for_weekday(year, week, day_number)
        if latest is None or report_date > latest['date']:
            latest = {'date': report_date, 'entry': entry}
    return latest


def _teamleiter_earliest_report(data, year, week, team):
    """Liefert die erste Tagesmeldung der ausgewählten KW als Vergleichsbasis."""
    earliest = None
    for date_key in data.get('daily_checkins', {}):
        try:
            report_date = dt.date.fromisoformat(str(date_key))
        except (TypeError, ValueError):
            continue
        iso = report_date.isocalendar()
        if (int(iso[0]), int(iso[1])) != (int(year), int(week)):
            continue
        entry = _teamleiter_daily_entry(data, report_date, team)
        if entry.get('checked_at') and (earliest is None or report_date < earliest['date']):
            earliest = {'date': report_date, 'entry': entry}

    legacy_entries = data.get('checkins', {}).get(_teamleiter_week_key(year, week), {}).get(team, {}) or {}
    for day_number, day_name in ((1, 'monday'), (3, 'wednesday')):
        entry = legacy_entries.get(day_name) or {}
        if not entry.get('checked_at'):
            continue
        report_date = _teamleiter_date_for_weekday(year, week, day_number)
        if earliest is None or report_date < earliest['date']:
            earliest = {'date': report_date, 'entry': entry}
    return earliest


def _teamleiter_report_snapshot(data, year, week, team):
    """Erfasst die Teamkennzahlen zum Zeitpunkt der Tagesmeldung."""
    key = _teamleiter_week_key(year, week)
    employees = [
        employee for employee in data.get('employees', [])
        if employee.get('active', True) and employee.get('team') == team
    ]
    attendance = data.get('attendance', {}).get(key, {})
    counts = {'present': 0, 'vacation': 0, 'sick': 0}
    for employee in employees:
        status = _text(attendance.get(str(employee.get('id')), {}).get('status')).casefold()
        counter = {'anwesend': 'present', 'urlaub': 'vacation', 'krank': 'sick'}.get(status)
        if counter:
            counts[counter] += 1
    team_capacity = _teamleiter_capacity(data, year, week).get(
        team, {'gross': 0.0, 'worked': 0.0, 'absence': 0.0, 'available': 0.0}
    )
    return {
        'active_employees': len(employees),
        'present': counts['present'],
        'vacation': counts['vacation'],
        'sick': counts['sick'],
        'gross': team_capacity['gross'],
        'worked': team_capacity.get('worked', team_capacity['gross'] - team_capacity['absence']),
        'absence': team_capacity['absence'],
        'available': team_capacity['available'],
    }


def _teamleiter_master_overview(data, year, week):
    key = _teamleiter_week_key(year, week)
    attendance = data.get('attendance', {}).get(key, {})
    daily_checkins = data.get('daily_checkins', {})
    capacity = _teamleiter_capacity(data, year, week)
    current_date = datetime.now().date()
    is_current_week = _teamleiter_is_current_week(year, week)
    current_weekday = int(current_date.isocalendar()[2]) if is_current_week else 0
    monday_date = _teamleiter_date_for_weekday(year, week, 1)
    wednesday_date = _teamleiter_date_for_weekday(year, week, 3)
    # Tagesmeldungen sind an jedem bisher begonnenen Arbeitstag fällig.
    workdays_due = min(current_weekday, 5) if is_current_week else 0
    overview = []
    totals = {
        'active_employees': 0,
        'present': 0,
        'vacation': 0,
        'sick': 0,
        'gross': 0.0,
        'worked': 0.0,
        'absence': 0.0,
        'available': 0.0,
        'team_count': len(TEAMLEITER_TEAMS),
        'required_checkins': len(TEAMLEITER_TEAMS) * workdays_due,
        'open_checkins': 0,
    }

    for team in TEAMLEITER_TEAMS:
        employees = [
            employee for employee in data.get('employees', [])
            if employee.get('active', True) and employee.get('team') == team
        ]
        counts = {'present': 0, 'vacation': 0, 'sick': 0}
        status_to_count = {'anwesend': 'present', 'urlaub': 'vacation', 'krank': 'sick'}
        for employee in employees:
            status = _text(attendance.get(str(employee.get('id')), {}).get('status')).casefold()
            counter = status_to_count.get(status)
            if counter:
                counts[counter] += 1

        team_capacity = capacity.get(team, {'gross': 0.0, 'worked': 0.0, 'absence': 0.0, 'available': 0.0})
        if is_current_week:
            for weekday in range(1, workdays_due + 1):
                report_date = _teamleiter_date_for_weekday(year, week, weekday)
                if not _teamleiter_daily_entry(data, report_date, team).get('checked_at'):
                    totals['open_checkins'] += 1
        latest_report = _teamleiter_latest_report(data, year, week, team)
        latest_entry = latest_report['entry'] if latest_report else {}
        latest_snapshot = latest_entry.get('snapshot') if isinstance(latest_entry.get('snapshot'), dict) else {}
        latest_is_today = bool(latest_report and latest_report['date'] == current_date)
        # Die Masterübersicht zeigt live die aktuell gepflegten Werte.
        # Der erste Check-in dient ausschließlich als Wochenstart-Baseline.
        latest_values = team_capacity
        baseline_report = _teamleiter_earliest_report(data, year, week, team)
        baseline_entry = baseline_report['entry'] if baseline_report else {}
        baseline_snapshot = baseline_entry.get('snapshot') if isinstance(baseline_entry.get('snapshot'), dict) else {}
        baseline_values = baseline_snapshot or team_capacity

        displayed_values = {
            'active_employees': latest_values.get('active_employees', len(employees)),
            'present': latest_values.get('present', counts['present']),
            'vacation': latest_values.get('vacation', counts['vacation']),
            'sick': latest_values.get('sick', counts['sick']),
            'gross': latest_values.get('gross', team_capacity['gross']),
            'worked': latest_values.get('worked', team_capacity.get('worked', 0.0)),
            'absence': latest_values.get('absence', team_capacity['absence']),
            'available': latest_values.get('available', team_capacity['available']),
        }
        baseline_worked = baseline_values.get('worked', baseline_values.get('gross', team_capacity['gross']) - baseline_values.get('absence', 0.0))
        row = {
            'team': team,
            **displayed_values,
            'attendance_percent': (displayed_values['worked'] / displayed_values['gross'] * 100.0) if displayed_values['gross'] else 0.0,
            'employee_percent': (displayed_values['present'] / displayed_values['active_employees'] * 100.0) if displayed_values['active_employees'] else 0.0,
            'delta_worked': displayed_values['worked'] - baseline_worked,
            'delta_absence': displayed_values['absence'] - baseline_values.get('absence', team_capacity['absence']),
            'delta_available': displayed_values['available'] - baseline_values.get('available', team_capacity['available']),
            'baseline_report': {'exists': bool(baseline_report), 'date': _teamleiter_daily_key(baseline_report['date']) if baseline_report else ''},
            'latest_report': {
                'exists': bool(latest_report),
                'is_today': latest_is_today,
                'date': _teamleiter_daily_key(latest_report['date']) if latest_report else '',
                'checked_at': _text(latest_entry.get('checked_at')),
                'checked_by': _text(latest_entry.get('checked_by')),
                **displayed_values,
            },
        }
        overview.append(row)
        for field in ('active_employees', 'present', 'vacation', 'sick', 'gross', 'worked', 'absence', 'available'):
            totals[field] += row[field]

    totals['open_checkins'] = 0
    return overview, totals


def _teamleiter_long_term_history(data, end_year, end_week, weeks=52):
    """Erzeugt belastbare Wochenwerte für die langfristige Entwicklung.

    Priorität je Woche und Team:
    1. gespeicherter Check-in-Snapshot,
    2. vorhandene Anwesenheitsdaten der Woche,
    3. bei der aktuellen KW die live berechneten Werte.

    Dadurch werden Wochen mit gepflegten Anwesenheitsdaten auch dann angezeigt,
    wenn noch kein separater Check-in-Snapshot vorhanden ist. Nicht vorhandene
    Wochen bleiben leer und werden nicht als Nullwerte dargestellt.
    """
    history = []
    end_monday = _teamleiter_date_for_weekday(end_year, end_week, 1)
    current_iso = datetime.now().isocalendar()
    current_key = (int(current_iso[0]), int(current_iso[1]))

    for offset in range(-(weeks - 1), 1):
        monday = end_monday + timedelta(weeks=offset)
        iso = monday.isocalendar()
        year = int(iso[0])
        week = int(iso[1])
        week_key = _teamleiter_week_key(year, week)
        teams_data = {}
        known_team_values = []

        live_capacity = _teamleiter_capacity(data, year, week)
        week_attendance = data.get('attendance', {}).get(week_key, {}) or {}

        for team in TEAMLEITER_TEAMS:
            values = None
            report = _teamleiter_latest_report(data, year, week, team)
            entry = report['entry'] if report else {}
            snapshot = entry.get('snapshot') if isinstance(entry.get('snapshot'), dict) else {}

            if snapshot:
                candidate = {
                    'active_employees': _number(snapshot.get('active_employees'), None),
                    'present': _number(snapshot.get('present'), None),
                    'gross': _number(snapshot.get('gross'), None),
                    'worked': _number(snapshot.get('worked'), None),
                    'available': _number(snapshot.get('available'), None),
                }
                if all(value is not None for value in candidate.values()):
                    values = candidate

            if values is None and (year, week) == current_key:
                employees = [
                    employee for employee in data.get('employees', [])
                    if employee.get('active', True) and employee.get('team') == team
                ]
                present = sum(
                    1 for employee in employees
                    if _text(week_attendance.get(str(employee.get('id')), {}).get('status')).casefold() == 'anwesend'
                )
                capacity = live_capacity.get(team, {})
                values = {
                    'active_employees': len(employees),
                    'present': present,
                    'gross': _number(capacity.get('gross'), 0.0),
                    'worked': _number(capacity.get('worked'), 0.0),
                    'available': _number(capacity.get('available'), 0.0),
                }

            if values is None and week_attendance:
                employees = [
                    employee for employee in data.get('employees', [])
                    if employee.get('active', True)
                    and employee.get('team') == team
                    and str(employee.get('id')) in week_attendance
                ]
                if employees:
                    present = sum(
                        1 for employee in employees
                        if _text(week_attendance.get(str(employee.get('id')), {}).get('status')).casefold() == 'anwesend'
                    )
                    capacity = live_capacity.get(team, {})
                    values = {
                        'active_employees': len(employees),
                        'present': present,
                        'gross': _number(capacity.get('gross'), 0.0),
                        'worked': _number(capacity.get('worked'), 0.0),
                        'available': _number(capacity.get('available'), 0.0),
                    }

            teams_data[team] = values
            if values is not None and all(value is not None for value in values.values()):
                known_team_values.append(values)

        # Auch Teilhistorien werden als Gesamtwert gezeichnet. So bleibt eine
        # gepflegte Teamwoche sichtbar, selbst wenn andere Teams noch leer sind.
        total = None
        if known_team_values:
            total = {
                field: sum(values[field] for values in known_team_values)
                for field in ('active_employees', 'present', 'gross', 'worked', 'available')
            }

        history.append({
            'year': year,
            'week': week,
            'label': f'KW {week:02d}/{str(year)[2:]}',
            'teams': teams_data,
            'total': total,
        })
    return history


# ---------------------------------------------------------------------------
# Buchungsquote: manuell gepflegte gebuchte Stunden je Mitarbeiter und KW im
# Verhältnis zu den geleisteten Anwesenheitsstunden.
# Ablage: data['bookings']['2025-KW-03'][mitarbeiter_id] = Stunden
# ---------------------------------------------------------------------------
TEAMLEITER_BOOKING_MAX_HOURS = 168.0


def _teamleiter_quote(booked, worked):
    if booked is None or not worked:
        return None
    return booked / worked * 100.0


def _teamleiter_booking_employees(data, week_key, team):
    """Aktive Mitarbeiter des Teams plus inaktive mit Buchung in dieser KW."""
    week_bookings = data.get('bookings', {}).get(week_key, {}) or {}
    return sorted(
        (
            employee for employee in data.get('employees', [])
            if employee.get('team') == team
            and (employee.get('active', True) or str(employee.get('id')) in week_bookings)
        ),
        key=lambda employee: _text(employee.get('name')).casefold(),
    )


def _teamleiter_booking_overview(data, year, week):
    """Gebuchte Stunden, Anwesenheitsstunden und Quote je Mitarbeiter/Team.

    Die Teamquote berücksichtigt nur Mitarbeiter mit erfassten Buchungen,
    damit halb gepflegte Wochen die Quote nicht künstlich senken.
    """
    key = _teamleiter_week_key(year, week)
    week_bookings = data.get('bookings', {}).get(key, {}) or {}
    teams = []
    totals = {'booked': 0.0, 'worked_booked': 0.0, 'worked': 0.0, 'entered': 0, 'employee_count': 0}

    for team in TEAMLEITER_TEAMS:
        rows = []
        team_sum = {'booked': 0.0, 'worked_booked': 0.0, 'worked': 0.0, 'entered': 0, 'employee_count': 0}
        for employee in _teamleiter_booking_employees(data, key, team):
            employee_id = str(employee.get('id'))
            worked = _teamleiter_employee_worked_hours(data, employee, key)
            raw = week_bookings.get(employee_id)
            booked = None if raw is None else _number(raw, None)
            rows.append({
                'id': employee_id,
                'personnel_number': _text(employee.get('personnel_number')),
                'name': _text(employee.get('name')),
                'active': bool(employee.get('active', True)),
                'weekly_hours': max(0.0, _number(employee.get('weekly_hours'))),
                'worked': worked,
                'booked': booked,
                'quote': _teamleiter_quote(booked, worked),
            })
            team_sum['employee_count'] += 1
            team_sum['worked'] += worked
            if booked is not None:
                team_sum['entered'] += 1
                team_sum['booked'] += booked
                team_sum['worked_booked'] += worked
        team_sum['quote'] = _teamleiter_quote(
            team_sum['booked'] if team_sum['entered'] else None, team_sum['worked_booked']
        )
        teams.append({'team': team, 'employees': rows, **team_sum})
        for field in ('booked', 'worked_booked', 'worked', 'entered', 'employee_count'):
            totals[field] += team_sum[field]

    totals['quote'] = _teamleiter_quote(
        totals['booked'] if totals['entered'] else None, totals['worked_booked']
    )
    return {'year': int(year), 'week': int(week), 'teams': teams, 'totals': totals}


def _teamleiter_booking_history(data, end_year, end_week, weeks=52):
    """Wochenverlauf der Buchungsquote je Team und gesamt (nur Wochen mit Buchungen)."""
    history = []
    end_monday = _teamleiter_date_for_weekday(end_year, end_week, 1)
    for offset in range(-(weeks - 1), 1):
        iso = (end_monday + timedelta(weeks=offset)).isocalendar()
        year, week = int(iso[0]), int(iso[1])
        point = {'year': year, 'week': week, 'label': f'KW {week:02d}/{str(year)[2:]}', 'teams': {}, 'total': None}
        if data.get('bookings', {}).get(_teamleiter_week_key(year, week)):
            overview = _teamleiter_booking_overview(data, year, week)
            for team_row in overview['teams']:
                if team_row['entered']:
                    point['teams'][team_row['team']] = {
                        'booked': team_row['booked'],
                        'worked': team_row['worked_booked'],
                        'quote': team_row['quote'],
                    }
            if overview['totals']['entered']:
                point['total'] = {
                    'booked': overview['totals']['booked'],
                    'worked': overview['totals']['worked_booked'],
                    'quote': overview['totals']['quote'],
                }
        history.append(point)
    return history


@app.route('/api/teamleiter-buchungen', methods=['POST'])
def teamleiter_booking_api():
    """Speichert gebuchte Stunden eines Mitarbeiters für eine beliebige KW.

    Leerer Wert (None/'') löscht die Buchung. Alle Wochen sind bearbeitbar.
    """
    payload = request.get_json(silent=True) or {}
    employee_id = _text(payload.get('employee_id'))
    year_week = _teamleiter_parse_week(payload.get('week'))
    if not employee_id or not year_week:
        return jsonify({'success': False, 'error': 'Mitarbeiter und Kalenderwoche sind erforderlich.'}), 400
    year, week = year_week
    try:
        dt.date.fromisocalendar(year, week, 1)
    except ValueError:
        return jsonify({'success': False, 'error': 'Ungültige Kalenderwoche.'}), 400

    raw_hours = payload.get('hours')
    clear = raw_hours is None or _text(raw_hours) == ''
    hours = None
    if not clear:
        hours = _number(_text(raw_hours).replace(',', '.'), None)
        if hours is None or hours < 0 or hours > TEAMLEITER_BOOKING_MAX_HOURS:
            return jsonify({'success': False, 'error': 'Bitte einen Wert zwischen 0 und 168 Stunden eingeben.'}), 400
        hours = round(hours, 2)

    with _TEAMLEITER_DATA_LOCK:
        data = _load_teamleiter_data()
        if not any(str(item.get('id')) == employee_id for item in data.get('employees', [])):
            return jsonify({'success': False, 'error': 'Mitarbeiter wurde nicht gefunden.'}), 404
        key = _teamleiter_week_key(year, week)
        week_bookings = data.setdefault('bookings', {}).setdefault(key, {})
        if clear:
            week_bookings.pop(employee_id, None)
            if not week_bookings:
                data['bookings'].pop(key, None)
        else:
            week_bookings[employee_id] = hours
        _save_teamleiter_data(data)

    return jsonify({'success': True, 'employee_id': employee_id, 'week': key, 'hours': hours})


TEAMLEITER_PRINT_WEEKS = 8


@app.route('/teamleiter-buchungen/druck/<team_name>', methods=['GET'])
def teamleiter_booking_print(team_name):
    """A3-Druckansicht (quer) der Buchungsquote eines Teams für den Teamboard-Aushang."""
    if team_name not in TEAMLEITER_TEAMS:
        return 'Unbekanntes Team', 404
    data = _load_teamleiter_data()
    now = datetime.now().isocalendar()
    try:
        year = int(request.args.get('year', now[0]))
        week = int(request.args.get('week', now[1]))
        week_start = dt.date.fromisocalendar(year, week, 1)
    except (TypeError, ValueError):
        return 'Ungültige Kalenderwoche', 400

    overview = _teamleiter_booking_overview(data, year, week)
    team_row = next(row for row in overview['teams'] if row['team'] == team_name)
    history = _teamleiter_booking_history(data, year, week, weeks=TEAMLEITER_PRINT_WEEKS)
    team_history = [
        {
            'label': point['label'],
            'quote': (point['teams'].get(team_name) or {}).get('quote'),
            'booked': (point['teams'].get(team_name) or {}).get('booked'),
            'worked': (point['teams'].get(team_name) or {}).get('worked'),
        }
        for point in history
    ]
    # Mitarbeiter mit Buchung zuerst, innerhalb davon alphabetisch.
    employees = sorted(
        team_row['employees'],
        key=lambda row: (row['booked'] is None, row['name'].casefold()),
    )
    return render_template(
        'teamleiter_buchungen_druck.html',
        team=team_name,
        team_row=team_row,
        employees=employees,
        team_history=team_history,
        selected_year=year,
        selected_week=week,
        week_start=week_start,
        week_end=week_start + timedelta(days=6),
        printed_at=datetime.now(),
        history_weeks=TEAMLEITER_PRINT_WEEKS,
    )


def _render_teamleiter_page(selected_team=None):
    data = _load_teamleiter_data()
    now = datetime.now().isocalendar()
    year = int(request.args.get('year', now[0]))
    week = int(request.args.get('week', now[1]))
    if selected_team and selected_team not in TEAMLEITER_TEAMS:
        return 'Unbekanntes Team', 404
    return render_template(
        'teamleiter_kapa.html',
        data=data,
        teams=TEAMLEITER_TEAMS,
        selected_team=selected_team,
        selected_year=year,
        selected_week=week,
        current_iso_year=int(now[0]),
        current_iso_week=int(now[1]),
        is_current_week=(year == int(now[0]) and week == int(now[1])),
        capacity=_teamleiter_capacity(data, year, week),
        absence_rate=int(_number(data.get('settings', {}).get('absence_rate'), TEAMLEITER_ABSENCE_RATE) * 100),
    )


@app.route('/teamleiter-master', methods=['GET'])
def teamleiter_master():
    data = _load_teamleiter_data()
    now = datetime.now().isocalendar()
    year = int(request.args.get('year', now[0]))
    week = int(request.args.get('week', now[1]))
    overview, totals = _teamleiter_master_overview(data, year, week)
    return render_template(
        'masteruebersicht.html',
        teams=TEAMLEITER_TEAMS,
        selected_year=year,
        selected_week=week,
        overview=overview,
        totals=totals,
        long_term_history=_teamleiter_long_term_history(data, year, week, weeks=52),
        booking_overview=_teamleiter_booking_overview(data, year, week),
        booking_history=_teamleiter_booking_history(data, year, week, weeks=52),
    )


@app.route('/teamleiter-kapa', methods=['GET'])
def teamleiter_kapa():
    return _render_teamleiter_page()


@app.route('/teamleiter_kapa_m1_<team_name>', methods=['GET'])
def teamleiter_kapa_team(team_name):
    return _render_teamleiter_page(team_name)


@app.route('/api/teamleiter-kapa', methods=['GET', 'POST'])
def teamleiter_kapa_api():
    data = _load_teamleiter_data()
    if request.method == 'GET':
        year = int(request.args.get('year', datetime.now().isocalendar()[0]))
        week = int(request.args.get('week', datetime.now().isocalendar()[1]))
        return jsonify({'data': data, 'capacity': _teamleiter_capacity(data, year, week)})

    payload = request.get_json(silent=True) or {}
    action = _text(payload.get('action'))

    if action == 'save_employee':
        requested_week = _teamleiter_parse_week(payload.get('week'))
        if not requested_week or not _teamleiter_is_current_week(*requested_week):
            return jsonify({'success': False, 'error': 'Nur die aktuelle Kalenderwoche kann bearbeitet werden.'}), 403
        employee = payload.get('employee') or {}
        name = _text(employee.get('name'))
        team = _text(employee.get('team'))
        weekly_hours = _number(employee.get('weekly_hours'))
        if not name or team not in TEAMLEITER_TEAMS or weekly_hours < 0:
            return jsonify({'success': False, 'error': 'Name, Team und Wochenstunden sind erforderlich.'}), 400
        personnel_number = _text(employee.get('personnel_number'))
        if any(
            str(item.get('personnel_number', '')) == personnel_number
            and str(item.get('id')) != _text(employee.get('id'))
            for item in data.get('employees', [])
        ):
            return jsonify({'success': False, 'error': 'Diese Personalnummer ist bereits vergeben.'}), 400
        if not personnel_number.isdigit() or int(personnel_number) <= 0:
            return jsonify({'success': False, 'error': 'Eine gültige Personalnummer ist erforderlich.'}), 400
        employee_id = _text(employee.get('id')) or personnel_number
        updated = {
            'id': employee_id,
            'personnel_number': personnel_number,
            'name': name,
            'team': team,
            'weekly_hours': weekly_hours,
            'active': bool(employee.get('active', True)),
        }
        data['employees'] = [item for item in data['employees'] if str(item.get('id')) != employee_id]
        data['employees'].append(updated)

    elif action == 'remove_employee':
        requested_week = _teamleiter_parse_week(payload.get('week'))
        if requested_week and not _teamleiter_is_current_week(*requested_week):
            return jsonify({'success': False, 'error': 'Nur die aktuelle Kalenderwoche kann bearbeitet werden.'}), 403
        employee_id = _text(payload.get('id'))
        for employee in data['employees']:
            if str(employee.get('id')) == employee_id:
                employee['active'] = False
                break

    elif action == 'save_attendance':
        employee_id = _text(payload.get('employee_id'))
        year_week = _teamleiter_parse_week(payload.get('week'))
        status = _text(payload.get('status')) or 'anwesend'
        hours = _number(payload.get('hours'))
        if not employee_id or not year_week or status not in {'anwesend', 'urlaub', 'krank'}:
            return jsonify({'success': False, 'error': 'Ungültige Anwesenheitsdaten.'}), 400
        year, week = year_week
        current_iso = datetime.now().isocalendar()
        if (year, week) != (int(current_iso[0]), int(current_iso[1])):
            return jsonify({'success': False, 'error': 'Nur die aktuelle Kalenderwoche kann bearbeitet werden.'}), 403
        employee = next(
            (item for item in data.get('employees', []) if str(item.get('id')) == employee_id),
            None,
        )
        if employee is None:
            return jsonify({'success': False, 'error': 'Mitarbeiter wurde nicht gefunden.'}), 404
        weekly_hours = max(0.0, _number(employee.get('weekly_hours')))
        # Server-seitige Begrenzung verhindert negative oder überhöhte Werte.
        # Der eingetragene Wert gilt für alle pflegbaren Status, auch bei
        # "Anwesend". Ein explizites 0,0 h bleibt dabei gültig.
        saved_hours = min(max(0.0, hours), weekly_hours)
        key = _teamleiter_week_key(year, week)
        data['attendance'].setdefault(key, {})[employee_id] = {'status': status, 'hours': saved_hours}

    elif action == 'save_checkin':
        year_week = _teamleiter_parse_week(payload.get('week'))
        team = _text(payload.get('team'))
        checked_by = _text(payload.get('checked_by')) or _text(session.get('username')) or 'Teamleiter'
        if not year_week or team not in TEAMLEITER_TEAMS:
            return jsonify({'success': False, 'error': 'Ungültige Check-in-Daten.'}), 400
        year, week = year_week
        if not _teamleiter_is_current_week(year, week):
            return jsonify({'success': False, 'error': 'Nur die aktuelle Kalenderwoche kann bearbeitet werden.'}), 403
        day = _text(payload.get('day')).lower()
        if day not in {'monday', 'tuesday', 'wednesday', 'thursday', 'friday'}:
            return jsonify({'success': False, 'error': 'Meldung muss an einem Arbeitstag abgegeben werden.'}), 400
        today = datetime.now().date()
        attendance_entries = data.get('attendance', {}).get(_teamleiter_week_key(year, week), {}) or {}
        employees = [
            employee for employee in data.get('employees', [])
            if employee.get('active', True) and employee.get('team') == team
        ]
        unchecked_employees = [
            employee for employee in employees
            if _text(attendance_entries.get(str(employee.get('id')), {}).get('status')).casefold()
            not in {'anwesend', 'urlaub', 'krank'}
        ]
        if unchecked_employees:
            return jsonify({
                'success': False,
                'error': f'{len(unchecked_employees)} Mitarbeiter sind noch ungeprüft. Bitte zuerst Anwesenheit, Urlaub oder Krank erfassen.'
            }), 400
        weekday_names = {
            0: 'monday',
            1: 'tuesday',
            2: 'wednesday',
            3: 'thursday',
            4: 'friday',
        }
        if day != weekday_names.get(today.weekday()):
            return jsonify({'success': False, 'error': 'Die Meldung kann nur für den heutigen Arbeitstag abgegeben werden.'}), 400
        daily_key = _teamleiter_daily_key(today)
        data.setdefault('daily_checkins', {}).setdefault(daily_key, {}).setdefault(team, {})['checkin'] = {
            'checked_at': datetime.now().isoformat(timespec='minutes'),
            'checked_by': checked_by,
            'required': day in {'monday', 'tuesday', 'wednesday', 'thursday', 'friday'},
            'snapshot': _teamleiter_report_snapshot(data, year, week, team),
        }

    elif action == 'save_settings':
        requested_week = _teamleiter_parse_week(payload.get('week'))
        if requested_week and not _teamleiter_is_current_week(*requested_week):
            return jsonify({'success': False, 'error': 'Nur die aktuelle Kalenderwoche kann bearbeitet werden.'}), 403
        rate = _number(payload.get('absence_rate'))
        if rate > 1:
            rate /= 100.0
        data['settings']['absence_rate'] = min(max(rate, 0.0), 1.0)

    else:
        return jsonify({'success': False, 'error': 'Unbekannte Aktion.'}), 400

    _save_teamleiter_data(data)
    return jsonify({'success': True, 'data': data})


def _load_known_pmnrs():
    """Liest alle Arbeitsplatznummern aus der Stammdatenbank (für die Admin-Ansicht)."""
    conn = pyodbc.connect(connectionString)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT PmNr FROM INFRADB.dbo.FAPOS WHERE Typ = 'A' AND PmNr IS NOT NULL")
        values = [_pmnr(row[0]) for row in cursor.fetchall() if row[0] is not None]
        return sorted({value for value in values if value})
    finally:
        conn.close()


@app.route('/kapa')
def kapa():
    auftrag_info = AuftragInfo.query.all()
    gruppe = session.get('abteilung', 'E1')
    planning_weeks = get_planning_weeks(before=6, after=6)

    first_monday = datetime.fromisocalendar(*planning_weeks[0], 1)
    last_monday = datetime.fromisocalendar(*planning_weeks[-1], 1)
    date_min = first_monday
    date_max = last_monday + timedelta(days=7)

    cfg = _load_pmnr_config()
    records = getJobs_weekly(gruppe, 20, 50, date_min, date_max)
    week_plan = build_week_plan(records, auftrag_info, planning_weeks, gruppe=gruppe)
    return render_template(
        'kapa.html',
        week_plan=week_plan,
        teams=_visible_columns(cfg),
        planning_weeks=planning_weeks,
        today_iso=datetime.now().date().isoformat(),
        current_iso=datetime.now().isocalendar(),
        current_year=int(datetime.now().isocalendar()[0]),
        current_week=int(datetime.now().isocalendar()[1]),
    )


@app.route('/kapa/pmnr', methods=['GET'])
def kapa_pmnr_admin():
    """Admin-Ansicht: Teams pflegen und PmNr zuordnen, auf die Blacklist setzen oder ohne Zuordnung lassen."""
    cfg = _load_pmnr_config()
    load_error = ''
    try:
        known = _load_known_pmnrs()
    except Exception:
        known = []
        load_error = 'Die PmNr-Liste aus der Datenbank konnte nicht geladen werden. Angezeigt werden nur bereits gepflegte PmNr.'

    all_pmnrs = sorted(set(known))
    rows = []
    for pmnr in all_pmnrs:
        if pmnr in cfg['blacklist']:
            mode, team = 'blacklist', ''
        elif pmnr in cfg['assignments']:
            mode, team = 'team', cfg['assignments'][pmnr]
        else:
            mode, team = 'unassigned', ''
        rows.append({'pmnr': pmnr, 'mode': mode, 'team': team, 'in_database': pmnr in known})

    team_rows = [
        {
            'name': team['name'],
            'hidden': team['hidden'],
            'count': sum(1 for value in cfg['assignments'].values() if value == team['name']),
        }
        for team in cfg['teams']
    ]

    return render_template(
        'kapa_pmnr_admin.html',
        teil_blacklist=cfg['teil_blacklist'],
        rows=rows,
        teams=cfg['teams'],
        team_rows=team_rows,
        unassigned_label=UNASSIGNED_LABEL,
        load_error=load_error,
        counts={
            'team': sum(1 for row in rows if row['mode'] == 'team'),
            'blacklist': sum(1 for row in rows if row['mode'] == 'blacklist'),
            'unassigned': sum(1 for row in rows if row['mode'] == 'unassigned'),
        },
    )


@app.route('/api/kapa/pmnr', methods=['POST'])
def kapa_pmnr_api():
    payload = request.get_json(silent=True) or {}
    pmnr = _pmnr(payload.get('pmnr'))
    mode = _text(payload.get('mode'))
    team = _text(payload.get('team'))

    if not pmnr:
        return jsonify({'success': False, 'error': 'Keine PmNr angegeben.'}), 400
    if mode not in {'team', 'blacklist', 'unassigned'}:
        return jsonify({'success': False, 'error': 'Ungültiger Modus.'}), 400

    with _PMNR_CONFIG_LOCK:
        cfg = _read_pmnr_config_unlocked()
        if mode == 'team' and team not in _team_names(cfg):
            return jsonify({'success': False, 'error': 'Unbekanntes Team.'}), 400
        cfg['assignments'].pop(pmnr, None)
        cfg['blacklist'] = [item for item in cfg['blacklist'] if item != pmnr]
        if mode == 'team':
            cfg['assignments'][pmnr] = team
        elif mode == 'blacklist':
            cfg['blacklist'].append(pmnr)
        _write_pmnr_config_unlocked(cfg)

    return jsonify({'success': True, 'pmnr': pmnr, 'mode': mode, 'team': team if mode == 'team' else ''})


TEIL_NUMBER_MAX_LENGTH = 100


@app.route('/api/kapa/teil-blacklist', methods=['POST'])
def kapa_teil_blacklist_api():
    payload = request.get_json(silent=True) or {}
    teil = _text(payload.get('teil')).strip()
    mode = _text(payload.get('mode'))

    if not teil:
        return jsonify({'success': False, 'error': 'Keine Teilenummer angegeben.'}), 400
    if len(teil) > TEIL_NUMBER_MAX_LENGTH:
        return jsonify({'success': False, 'error': 'Teilenummer ist zu lang.'}), 400
    if mode not in {'add', 'remove'}:
        return jsonify({'success': False, 'error': 'Ungültiger Modus.'}), 400

    with _PMNR_CONFIG_LOCK:
        cfg = _read_pmnr_config_unlocked()
        current = list(cfg['teil_blacklist'])
        if mode == 'add' and teil not in current:
            current.append(teil)
        if mode == 'remove':
            current = [item for item in current if item != teil]
        cfg['teil_blacklist'] = current
        _write_pmnr_config_unlocked(cfg)

    return jsonify({'success': True, 'teil': teil, 'mode': mode, 'teil_blacklist': current})


TEAM_NAME_MAX_LENGTH = 40


def _validate_team_name(name, cfg, exclude=None):
    """Prüft einen Teamnamen; exclude ist der aktuelle Name bei Umbenennung."""
    if not name:
        return 'Bitte einen Teamnamen eingeben.'
    if len(name) > TEAM_NAME_MAX_LENGTH:
        return f'Der Teamname darf maximal {TEAM_NAME_MAX_LENGTH} Zeichen lang sein.'
    if ':' in name:
        return 'Der Teamname darf kein Doppelpunkt enthalten.'
    if name == UNASSIGNED_LABEL:
        return 'Dieser Name ist reserviert.'
    for team in cfg['teams']:
        if team['name'].casefold() == name.casefold() and team['name'] != exclude:
            return 'Ein Team mit diesem Namen existiert bereits.'
    return None


@app.route('/api/kapa/teams', methods=['POST'])
def kapa_teams_api():
    payload = request.get_json(silent=True) or {}
    action = _text(payload.get('action'))
    name = _text(payload.get('name'))

    with _PMNR_CONFIG_LOCK:
        cfg = _read_pmnr_config_unlocked()
        team = next((item for item in cfg['teams'] if item['name'] == name), None)

        if action == 'create':
            error = _validate_team_name(name, cfg)
            if error:
                return jsonify({'success': False, 'error': error}), 400
            cfg['teams'].append({'name': name, 'hidden': False})

        elif action == 'rename':
            new_name = _text(payload.get('new_name'))
            if team is None:
                return jsonify({'success': False, 'error': 'Team nicht gefunden.'}), 404
            error = _validate_team_name(new_name, cfg, exclude=name)
            if error:
                return jsonify({'success': False, 'error': error}), 400
            team['name'] = new_name
            cfg['assignments'] = {
                pmnr: (new_name if value == name else value)
                for pmnr, value in cfg['assignments'].items()
            }

        elif action == 'toggle_hidden':
            if team is None:
                return jsonify({'success': False, 'error': 'Team nicht gefunden.'}), 404
            team['hidden'] = bool(payload.get('hidden'))

        elif action == 'delete':
            if team is None:
                return jsonify({'success': False, 'error': 'Team nicht gefunden.'}), 404
            cfg['teams'] = [item for item in cfg['teams'] if item['name'] != name]
            # Zugeordnete PmNr werden zu "Ohne Zuordnung".
            cfg['assignments'] = {
                pmnr: value for pmnr, value in cfg['assignments'].items() if value != name
            }

        else:
            return jsonify({'success': False, 'error': 'Unbekannte Aktion.'}), 400

        _write_pmnr_config_unlocked(cfg)

    return jsonify({'success': True})


def _load_feinplanung_map():
    """Liefert {(FA, PmNr): {(Jahr, KW): Stunden}} für alle Feinplanungen."""
    result = {}
    for row in Feinplanung.query.all():
        result.setdefault((row.fa_nr, row.pmnr), {})[(row.jahr, row.kw)] = float(row.stunden or 0.0)
    return result


PROJECT_KEY_PREFIX = 'PROJ:'
PROJECT_MODE_FILE = os.path.join(os.path.dirname(os.path.abspath(PMNR_CONFIG_FILE)), 'kapa_project_mode.json')
_PROJECT_MODE_LOCK = threading.Lock()


def _read_project_store_unlocked():
    store = {'projects': set(), 'comments': {}}
    if not os.path.exists(PROJECT_MODE_FILE):
        return store
    try:
        with open(PROJECT_MODE_FILE, 'r', encoding='utf-8') as handle:
            raw = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return store
    store['projects'] = {_text(item) for item in raw.get('projects', []) if _text(item)}
    comments = raw.get('comments', {}) if isinstance(raw.get('comments'), dict) else {}
    store['comments'] = {_text(k): _text(v) for k, v in comments.items() if _text(k) and _text(v)}
    return store


def _write_project_store_unlocked(store):
    temporary_file = PROJECT_MODE_FILE + '.tmp'
    with open(temporary_file, 'w', encoding='utf-8') as handle:
        json.dump({
            'projects': sorted(store['projects']),
            'comments': store['comments'],
        }, handle, ensure_ascii=False, indent=2)
    os.replace(temporary_file, PROJECT_MODE_FILE)


def _load_project_store():
    with _PROJECT_MODE_LOCK:
        return _read_project_store_unlocked()


def _load_project_modes():
    """Liefert die Projektnummern, die als Projekt geplant werden."""
    return _load_project_store()['projects']


def _save_project_modes(projects):
    with _PROJECT_MODE_LOCK:
        store = _read_project_store_unlocked()
        store['projects'] = set(projects)
        _write_project_store_unlocked(store)


def _load_project_fa_numbers(proj):
    """Alle FA-Nummern eines Projekts laut FAPOS."""
    conn = pyodbc.connect(connectionString)
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT DISTINCT FAPOS.Auftrag
            FROM INFRADB.dbo.FAPOS AS FAPOS
            WHERE CONVERT(varchar(100), FAPOS.Proj) = ?
              AND FAPOS.Typ = 'A'
              AND FAPOS.Stat <> 'E'
            """,
            (proj,)
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    return sorted({_text(row[0]) for row in rows if _text(row[0])})


def _group_join_clause(gruppe):
    """Nur FA der gewählten Teilegruppe (TEILE.Gruppe); ohne Gruppe keine Einschränkung."""
    if gruppe is None:
        return '', ()
    return ('JOIN INFRADB.dbo.TEILE AS TEILE ON FAPOS.Teil = TEILE.Teil AND TEILE.Gruppe = ?', (gruppe,))


def _load_project_fa_counts(projects, gruppe=None):
    """Anzahl der FA je Projekt laut FAPOS, nur der gewählten Teilegruppe, unabhängig vom Zeitraum."""
    projects = [item for item in projects if item]
    counts = {}
    if not projects:
        return counts
    group_join, group_params = _group_join_clause(gruppe)
    conn = pyodbc.connect(connectionString)
    try:
        cursor = conn.cursor()
        for start in range(0, len(projects), 500):
            chunk = projects[start:start + 500]
            placeholders = ', '.join('?' for _ in chunk)
            cursor.execute(
                f"""
                SELECT CONVERT(varchar(100), FAPOS.Proj), COUNT(DISTINCT FAPOS.Auftrag)
                FROM INFRADB.dbo.FAPOS AS FAPOS
                {group_join}
                WHERE CONVERT(varchar(100), FAPOS.Proj) IN ({placeholders})
                  AND FAPOS.Typ = 'A'
                  AND FAPOS.Stat <> 'E'
                GROUP BY CONVERT(varchar(100), FAPOS.Proj)
                """,
                (*group_params, *chunk)
            )
            for proj, count in cursor.fetchall():
                counts[_text(proj)] = int(count or 0)
    finally:
        conn.close()
    return counts


def _load_project_texts(projects):
    """Projektbezeichnungen aus TEXTE1 (Schlüssel = Projektnummer), wie in der E-Mob-Planung."""
    projects = [item for item in projects if item]
    texts = {}
    if not projects:
        return texts
    conn = pyodbc.connect(connectionString)
    try:
        cursor = conn.cursor()
        for start in range(0, len(projects), 500):
            chunk = projects[start:start + 500]
            placeholders = ', '.join('?' for _ in chunk)
            cursor.execute(
                f"""
                SELECT LTRIM(RTRIM(CONVERT(nvarchar(100), T.Schluessel))), T.[Text]
                FROM INFRADB.dbo.TEXTE1 AS T WITH (NOLOCK)
                WHERE LTRIM(RTRIM(CONVERT(nvarchar(100), T.Schluessel))) IN ({placeholders})
                """,
                tuple(chunk)
            )
            for key, text in cursor.fetchall():
                key_text = _text(key)
                if key_text and _text(text) and key_text not in texts:
                    texts[key_text] = _text(text)
    finally:
        conn.close()
    return texts


def _load_project_open_fas(projects, gruppe=None):
    """Alle nicht erledigten FA je Projekt laut FAPOS der gewählten Teilegruppe, je Arbeitsgang gelesen."""
    result = defaultdict(dict)
    projects = [item for item in projects if item]
    if not projects:
        return {}
    conn = pyodbc.connect(connectionString)
    try:
        cursor = conn.cursor()
        for start in range(0, len(projects), 500):
            chunk = projects[start:start + 500]
            placeholders = ', '.join('?' for _ in chunk)
            group_where = 'AND TEILE.Gruppe = ?' if gruppe is not None else ''
            group_params = (gruppe,) if gruppe is not None else ()
            cursor.execute(
                f"""
                SELECT CONVERT(varchar(100), FAPOS.Proj), FAPOS.Auftrag, FAPOS.PmNr,
                       FAPOS.Teil, TEILE.Bez, FAPOS.Zustand, FAPOS.Mng
                FROM INFRADB.dbo.FAPOS AS FAPOS
                LEFT JOIN INFRADB.dbo.TEILE AS TEILE ON FAPOS.Teil = TEILE.Teil
                WHERE CONVERT(varchar(100), FAPOS.Proj) IN ({placeholders})
                  AND FAPOS.Typ = 'A'
                  AND FAPOS.Stat <> 'E'
                  {group_where}
                """,
                (*chunk, *group_params)
            )
            for proj, auftrag, pmnr, teil, bez, zustand, mng in cursor.fetchall():
                project = _text(proj)
                order = _text(auftrag)
                entry = result[project].get(order)
                if entry is None:
                    entry = {
                        'auftrag': order, 'teil': _text(teil), 'bez': _text(bez),
                        'zustand': _text(zustand), 'mng': _number(mng), 'steps': [],
                    }
                    result[project][order] = entry
                else:
                    if _number(zustand, 999) < _number(entry['zustand'], 999):
                        entry['zustand'] = _text(zustand)
                    entry['mng'] = max(entry['mng'], _number(mng))
                step = {'zustand': _text(zustand), 'pmnr': _text(pmnr)}
                if step not in entry['steps']:
                    entry['steps'].append(step)
    finally:
        conn.close()
    return {
        project: sorted(orders.values(), key=lambda item: item['auftrag'])
        for project, orders in result.items()
    }

def _load_fa_projekt(fa_nr):
    """Projektnummer eines FA laut FAPOS, leer wenn keine vorhanden."""
    conn = pyodbc.connect(connectionString)
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT TOP 1 CONVERT(varchar(100), FAPOS.Proj)
            FROM INFRADB.dbo.FAPOS AS FAPOS
            WHERE FAPOS.Auftrag = ?
              AND FAPOS.Typ = 'A'
              AND FAPOS.Stat <> 'E'
            """,
            (fa_nr,)
        )
        row = cursor.fetchone()
    finally:
        conn.close()
    return _text(row[0]) if row else ''


def _load_fa_positions(fa_nr, by_project=False):
    """Liest die Arbeitspositionen eines FA (oder Projekts) aus FAPOS, aggregiert je PmNr."""
    conn = pyodbc.connect(connectionString)
    try:
        cursor = conn.cursor()
        where_clause = (
            "CONVERT(varchar(100), FAPOS.Proj) = ?" if by_project else "FAPOS.Auftrag = ?"
        )
        cursor.execute(
            f"""
            SELECT FAPOS.PmNr, FAPOS.StartTermPlan, FAPOS.EndTermPlan, FAPOS.Zeit
            FROM INFRADB.dbo.FAPOS AS FAPOS
            WHERE {where_clause}
              AND FAPOS.Typ = 'A'
              AND FAPOS.Stat <> 'E'
            """,
            (fa_nr,)
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    per_pmnr = {}
    for pmnr, start, end, zeit in rows:
        if start is None:
            continue
        pmnr_text = _pmnr(pmnr)
        end = end or start
        entry = per_pmnr.get(pmnr_text)
        if entry is None:
            per_pmnr[pmnr_text] = {'pmnr': pmnr_text, 'start': start, 'end': end, 'minutes': 0.0}
            entry = per_pmnr[pmnr_text]
        entry['start'] = min(entry['start'], start)
        entry['end'] = max(entry['end'], end)
        entry['minutes'] += _number(zeit)
    return sorted(per_pmnr.values(), key=lambda item: item['pmnr'])


def _load_positions_for_key(key):
    """Positionen für einen FA oder, bei PROJ:-Schlüsseln, für ein Projekt.

    Nur PmNr, die einem sichtbaren Team zugeordnet sind (ohne Blacklist, ohne Ohne Zuordnung).
    """
    if key.startswith(PROJECT_KEY_PREFIX):
        positions = _load_fa_positions(key[len(PROJECT_KEY_PREFIX):], by_project=True)
    else:
        positions = _load_fa_positions(key)

    cfg = _load_pmnr_config()
    excluded = _excluded_pmnrs(cfg)
    visible_teams = {name for name in _visible_columns(cfg) if name != UNASSIGNED_LABEL}
    return [
        item for item in positions
        if item['pmnr'] not in excluded
        and _team_for_pmnr(item['pmnr'], cfg) in visible_teams
    ]


def _iso_weeks_between(start, end):
    """Alle ISO-Kalenderwochen (Jahr, KW) von start bis end, jeweils inklusive."""
    current = start - timedelta(days=start.weekday())
    last = end - timedelta(days=end.weekday())
    weeks = []
    while current <= last:
        iso = current.isocalendar()
        weeks.append((int(iso[0]), int(iso[1])))
        current += timedelta(days=7)
    return weeks


def _date_text(value):
    return value.strftime('%d.%m.%Y') if hasattr(value, 'strftime') else _text(value)


@app.route('/api/kapa/feinplanung', methods=['GET'])
def kapa_feinplanung_get():
    fa = _text(request.args.get('fa'))
    if not fa:
        return jsonify({'success': False, 'error': 'Keine FA-Nummer angegeben.'}), 400

    positions = _load_positions_for_key(fa)
    shown_pmnrs = {item for item in _text(request.args.get('pmnrs')).split(',') if item}
    if shown_pmnrs:
        positions = [item for item in positions if item['pmnr'] in shown_pmnrs]
    if not positions:
        return jsonify({'success': False, 'error': 'Keine Arbeitspositionen für diesen Auftrag gefunden.'}), 404

    modes = _load_project_modes()
    if fa.startswith(PROJECT_KEY_PREFIX):
        projekt = fa[len(PROJECT_KEY_PREFIX):]
        projekt_aktiv = True
        fa_fein_anzahl = 0
    else:
        projekt = _load_fa_projekt(fa)
        projekt_aktiv = bool(projekt) and projekt in modes
        fa_fein_anzahl = 0
        if projekt and not projekt_aktiv:
            project_fas = _load_project_fa_numbers(projekt)
            if project_fas:
                fa_fein_anzahl = len({
                    row.fa_nr for row in Feinplanung.query.filter(
                        Feinplanung.fa_nr.in_(project_fas)
                    ).all()
                })

    planned_by_pmnr = {}
    for row in Feinplanung.query.filter_by(fa_nr=fa).all():
        planned_by_pmnr.setdefault(row.pmnr, {})[(row.jahr, row.kw)] = float(row.stunden or 0.0)

    items = []
    for position in positions:
        planned = planned_by_pmnr.get(position['pmnr'], {})
        weeks = _iso_weeks_between(position['start'], position['end'])
        items.append({
            'pmnr': position['pmnr'],
            'start': _date_text(position['start']),
            'end': _date_text(position['end']),
            'zeit_stunden': round(position['minutes'] / 60.0, 2),
            'fein_aktiv': bool(planned),
            'kws': [
                {
                    'jahr': year,
                    'kw': week,
                    'label': f'KW {week:02d}/{year}',
                    'stunden': planned.get((year, week), 0.0),
                }
                for year, week in weeks
            ],
        })
    return jsonify({
        'success': True,
        'fa': fa,
        'positionen': items,
        'projekt': projekt,
        'projekt_aktiv': projekt_aktiv,
        'fa_fein_anzahl': fa_fein_anzahl,
    })


@app.route('/api/kapa/project-comment', methods=['POST'])
def kapa_project_comment_post():
    payload = request.get_json(silent=True) or {}
    proj = _text(payload.get('projekt'))
    comment = sanitize_comment_html(payload.get('comment'))
    if not proj:
        return jsonify({'success': False, 'error': 'Keine Projektnummer angegeben.'}), 400
    if comment_plain_length(comment) > _COMMENT_MAX_CHARS:
        return jsonify({'success': False, 'error': 'Die Bemerkung darf maximal 2000 Zeichen enthalten.'}), 400
    with _PROJECT_MODE_LOCK:
        store = _read_project_store_unlocked()
        if comment:
            store['comments'][proj] = comment
        else:
            store['comments'].pop(proj, None)
        _write_project_store_unlocked(store)
    return jsonify({'success': True, 'projekt': proj, 'comment': comment})


@app.route('/api/kapa/project-mode', methods=['POST'])
def kapa_project_mode_post():
    payload = request.get_json(silent=True) or {}
    proj = _text(payload.get('projekt'))
    enabled = bool(payload.get('enabled'))
    if not proj:
        return jsonify({'success': False, 'error': 'Keine Projektnummer angegeben.'}), 400

    modes = _load_project_modes()
    project_key = PROJECT_KEY_PREFIX + proj
    if enabled and proj not in modes:
        # Keine automatische Zusammenführung: Die Projektplanung startet mit eigenen Werten.
        modes.add(proj)
        _save_project_modes(modes)
    elif not enabled and proj in modes:
        modes.discard(proj)
        _save_project_modes(modes)

    return jsonify({'success': True, 'projekt_aktiv': enabled})


@app.route('/api/kapa/feinplanung', methods=['POST'])
def kapa_feinplanung_post():
    payload = request.get_json(silent=True) or {}
    fa = _text(payload.get('fa'))
    pmnr = _text(payload.get('pmnr'))
    entries = payload.get('entries') or []

    if not fa or not pmnr:
        return jsonify({'success': False, 'error': 'FA-Nummer und PmNr sind erforderlich.'}), 400

    positions = {item['pmnr']: item for item in _load_positions_for_key(fa)}
    if pmnr not in positions:
        return jsonify({'success': False, 'error': 'Die PmNr gehört nicht zu diesem Auftrag.'}), 400
    position = positions[pmnr]
    allowed = set(_iso_weeks_between(position['start'], position['end']))

    cleaned = {}
    for entry in entries:
        try:
            year = int(entry.get('jahr'))
            week = int(entry.get('kw'))
            hours = float(str(entry.get('stunden') or 0).replace(',', '.'))
        except (TypeError, ValueError, AttributeError):
            return jsonify({'success': False, 'error': 'Ungültige Eingabe.'}), 400
        if (year, week) not in allowed:
            return jsonify({'success': False, 'error': f'KW {week:02d}/{year} liegt nicht im Zeitraum des Auftrags.'}), 400
        if hours < 0:
            return jsonify({'success': False, 'error': 'Stunden dürfen nicht negativ sein.'}), 400
        if hours > 0:
            cleaned[(year, week)] = round(hours, 2)

    # Vollständig ersetzen: alte Werte dieses FA/PmNr löschen, neue schreiben.
    Feinplanung.query.filter_by(fa_nr=fa, pmnr=pmnr).delete()
    now = datetime.now()
    user = _text(session.get('username'))
    for (year, week), hours in cleaned.items():
        db.session.add(Feinplanung(
            fa_nr=fa, pmnr=pmnr, jahr=year, kw=week,
            stunden=hours, bearbeiter=user, geaendert=now,
        ))
    db.session.commit()

    total = sum(cleaned.values())
    zeit_hours = position['minutes'] / 60.0
    warning = ''
    if cleaned and abs(total - zeit_hours) > 0.05:
        warning = f'PmNr {pmnr}: Summe {total:.1f} h weicht von der Auftragszeit {zeit_hours:.1f} h ab.'
    return jsonify({
        'success': True,
        'summe': round(total, 2),
        'zeit_stunden': round(zeit_hours, 2),
        'warnung': warning,
    })
