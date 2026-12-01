"""Read school-exported Word timetables and expand rules; never calls a backend."""
import argparse
import json
from pathlib import Path
import re
import zipfile
from datetime import date, datetime, timedelta, timezone
import xml.etree.ElementTree as ET

NS={'w':'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
W='{'+NS['w']+'}'
DAYS={'星期一':0,'星期二':1,'星期三':2,'星期四':3,'星期五':4,'星期六':5,'星期日':6,'星期天':6}


def text_of(cell):
    parts=[]
    for node in cell.iter():
        if node.tag==W+'t': parts.append(node.text or '')
        elif node.tag in {W+'br',W+'p'}: parts.append('\n')
    return ''.join(parts).strip()


def load_xml(path):
    if path.stat().st_size>20*1024*1024:
        raise ValueError('文件过大')
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            entry=archive.getinfo('word/document.xml')
            if entry.file_size>40*1024*1024: raise ValueError('课表正文过大')
            data=archive.read(entry)
    else:
        data=path.read_bytes()
    if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
        raise ValueError('不支持带外部实体声明的文件')
    root=ET.fromstring(data)
    document=root if root.tag==W+'document' else root.find('.//w:document',NS)
    if document is None: raise ValueError('不是当前支持的Word XML课表')
    return document


def span_of(cell):
    node=cell.find('w:tcPr/w:gridSpan',NS)
    value=int(node.get(W+'val','1')) if node is not None else 1
    if not 1<=value<=64: raise ValueError('无效的表格合并宽度')
    return value


def parse_entry(raw):
    fields=raw.split('/')
    if len(fields)!=5: raise ValueError('课程字段数量不匹配：'+raw)
    rule,course,teacher,location,students=fields
    match=re.fullmatch(r'([\d,，、\-]+)(每周|单周|双周)',rule.strip())
    if not match: raise ValueError('未知周次规则：'+rule)
    weeks=set()
    for item in re.split('[,，、]',match[1]):
        values=item.split('-')
        start,end=int(values[0]),int(values[-1])
        if not 1<=start<=end<=53: raise ValueError('周次超出范围')
        weeks.update(range(start,end+1))
    if match[2]=='单周': weeks={w for w in weeks if w%2==1}
    if match[2]=='双周': weeks={w for w in weeks if w%2==0}
    category=re.match(r'^本\(([^)]+)\)',course)
    if category: course=course[category.end():]
    return {'course':course,'teacher':teacher,'location':location,'weeks':sorted(weeks),
            'week_rule':rule,'category':category[1] if category else '', 'students':students,'source_text':raw}


def parse_timetable(path):
    doc=load_xml(path)
    tables=doc.findall('.//w:tbl',NS)
    if len(tables)!=1: raise ValueError('需要唯一的课表表格')
    rows=tables[0].findall('w:tr',NS)
    if not 2<=len(rows)<=100: raise ValueError('课表行数超出支持范围')
    columns={}
    index=0
    for cell in rows[0].findall('w:tc',NS):
        span=span_of(cell)
        name=text_of(cell)
        for column in range(index,index+span):
            columns[column]=DAYS.get(name)
        index+=span
        if index>64: raise ValueError('课表列数超出支持范围')
    grid_size=index
    rules=[]
    active={}
    periods={}
    for row in rows[1:]:
        cells=row.findall('w:tc',NS)
        period_text=text_of(cells[0])
        m=re.search(r'第(\d+)节\s*(\d\d:\d\d)\s*[~～]\s*(\d\d:\d\d)',period_text)
        if not m: raise ValueError('缺少节次或时间：'+period_text)
        period=int(m[1])
        periods[period]=(m[2],m[3])
        column=0
        for cell in cells:
            span=span_of(cell)
            covered=tuple(range(column,column+span))
            day_values={columns.get(i) for i in covered}
            raw=text_of(cell)
            merge=cell.find('w:tcPr/w:vMerge',NS)
            continuation=merge is not None and merge.get(W+'val')!='restart'
            if None not in day_values and len(day_values)==1:
                if continuation:
                    refs={id(active.get(i)):active.get(i) for i in covered if active.get(i) is not None}
                    if len(refs)>1: raise ValueError('纵向合并没有唯一的起始课程')
                    entries=next(iter(refs.values())) if refs else []
                    for entry in entries:
                        entry['period_end']=period
                        entry['end_time']=m[3]
                else:
                    entries=[]
                    if raw:
                        for part in raw.splitlines():
                            if not part.strip(): continue
                            entry=parse_entry(part.strip())
                            entry.update(weekday=next(iter(day_values)), period_start=period,
                                         period_end=period,start_time=m[2],end_time=m[3])
                            rules.append(entry)
                            entries.append(entry)
                    for i in covered: active[i]=entries or None
            column+=span
        if column!=grid_size: raise ValueError('表格网格宽度不一致')
    title=''.join(n.text or '' for n in doc.find('w:body',NS).find('w:p',NS).findall('.//w:t',NS))
    return {'source_file':path.name,'title':title,'format':'docx' if zipfile.is_zipfile(path) else 'Flat OPC Word XML',
            'periods':{str(k):v for k,v in periods.items()},'rules':rules,
            'summary':{'unique_courses':len({r['course'] for r in rules}), 'weekly_rules':len(rules),
                       'dated_sessions_if_expanded':sum(len(r['weeks']) for r in rules),
                       'missing_location_rules':sum(not r['location'] for r in rules)},
            'needs_first_week_monday':True}


def expand_rules(timetable,first_monday):
    monday=date.fromisoformat(first_monday)
    if monday.weekday()!=0: raise ValueError('第1周周一的日期必须是星期一')
    sessions=[]
    for rule in timetable['rules']:
        for week in rule['weeks']:
            day=monday+timedelta(weeks=week-1,days=rule['weekday'])
            sessions.append({'payload':{'course':rule['course'],'location':rule['location'],
                             'start_at':day.isoformat()+'T'+rule['start_time']+':00+08:00',
                             'end_at':day.isoformat()+'T'+rule['end_time']+':00+08:00'},
                             'metadata':{'week':week,'teacher':rule['teacher'],'source_file':timetable['source_file']}})
    return sorted(sessions,key=lambda r:(r['payload']['start_at'],r['payload']['course']))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('files',nargs='+',type=Path)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--first-week-monday')
    args=parser.parse_args()
    args.out.mkdir(parents=True,exist_ok=True)
    for path in args.files:
        result=parse_timetable(path)
        if args.first_week_monday:
            result['sessions']=expand_rules(result,args.first_week_monday)
        target=args.out/(path.stem+'.json')
        target.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print(json.dumps({'file':path.name,**result['summary']},ensure_ascii=False))


if __name__=='__main__': main()
