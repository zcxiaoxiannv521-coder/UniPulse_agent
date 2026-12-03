from copy import deepcopy
from datetime import date
from html.parser import HTMLParser

from web.school_schedule import PERIODS, week_grid

MONDAY = date(2026, 12, 7)


def course(name, start, end, day='2026-12-07'):
    return {'course': name, 'location': '教室A', 'start_at': f'{day}T{start}:00+08:00',
            'end_at': f'{day}T{end}:00+08:00'}


class Rows(HTMLParser):
    def __init__(self, html):
        super().__init__(); self.rows=[]; self.feed(html)
    def handle_starttag(self, tag, attrs):
        if tag == 'tr': self.rows.append([])
        if tag in {'td','th'}: self.rows[-1].append(dict(attrs))


def test_empty_week_has_exactly_eleven_periods_and_seven_days():
    html = week_grid([], MONDAY, MONDAY)
    rows = Rows(html).rows
    assert len(rows) == 12
    assert all(len(row) == 8 for row in rows)
    assert PERIODS == (('08:00','08:45'),('08:55','09:40'),('10:10','10:55'),
                       ('11:05','11:50'),('14:20','15:05'),('15:15','16:00'),
                       ('16:30','17:15'),('17:25','18:10'),('19:00','19:45'),
                       ('19:55','20:40'),('20:50','21:35'))


def test_double_period_course_occupies_two_rows_once_without_mutation():
    courses = [course('连堂课','08:00','09:40')]; before=deepcopy(courses)
    html = week_grid(courses, MONDAY, MONDAY)
    rows = Rows(html).rows
    assert rows[1][1]['rowspan'] == '2'
    assert len(rows[2]) == 7
    assert html.count('连堂课') == 1
    assert '08:00—09:40' in html
    assert courses == before


def test_afternoon_evening_and_boundary_start_use_correct_period():
    courses = [course('下午课','14:20','16:00'),course('晚课','20:50','21:35'),
               course('第三节','10:10','10:55')]
    rows=Rows(week_grid(courses, MONDAY, MONDAY)).rows
    assert rows[5][1]['rowspan']=='2'
    assert rows[11][1]['rowspan']=='1'
    assert rows[3][1]['rowspan']=='1'


def test_overlapping_courses_and_nonstandard_sessions_are_not_hidden():
    html=week_grid([course('课程一','08:00','09:40'),course('课程二','08:55','10:55'),
                    course('午间研讨','12:30','13:30')],MONDAY,MONDAY)
    assert all(html.count(name)==1 for name in ('课程一','课程二','午间研讨'))
    assert Rows(html).rows[1][1]['rowspan']=='3'
    assert '其他时段' in html
    assert '12:30—13:30' in html


def test_timezone_date_filter_and_html_escaping():
    item=course('<script>bad</script>','08:00','08:45')
    item['location']='<b>教室</b>'
    outside=course('下周课程','08:00','08:45',day='2026-12-14')
    html=week_grid([item,outside],MONDAY,MONDAY)
    assert '<script>' not in html and '&lt;script&gt;' in html
    assert '&lt;b&gt;教室&lt;/b&gt;' in html
    assert '下周课程' not in html
