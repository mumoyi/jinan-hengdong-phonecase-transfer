"""Read link cells without evaluating formulas, macros, or external connections."""
import io
import posixpath
import re
import struct
import zipfile
import xml.etree.ElementTree as ET
from link_input import parse_links

MAX_FILE = 20 * 1024 * 1024
MAX_CELLS = 200_000
NS = {'s':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
REL = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
HYPERLINK = re.compile(r'^\s*=?\s*HYPERLINK\s*\(\s*"((?:[^"]|"")*)"\s*[,;)]',re.I)


def formula_link(formula):
    match=HYPERLINK.match(formula or '')
    return match[1].replace('""','"') if match else ''


def xlsx_cells(raw,selected):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if sum(f.file_size for f in z.infolist())>200*1024*1024:raise ValueError('表格解压后过大，请拆分导入')
        rels={n.get('Id'):n.get('Target') for n in ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))}
        strings=[]
        if selected!=[] and 'xl/sharedStrings.xml' in z.namelist():
            with z.open('xl/sharedStrings.xml') as stream:
                for _,n in ET.iterparse(stream,events=['end']):
                    if n.tag.endswith('}si'):
                        strings.append(''.join(n.itertext()));n.clear()
        sheets=ET.fromstring(z.read('xl/workbook.xml')).find('s:sheets',NS)
        for sheet in sheets:
            meta={'name':sheet.get('name'),'hidden':sheet.get('state','visible')!='visible'}
            if (selected is None and meta['hidden']) or (selected is not None and meta['name'] not in selected):
                yield meta,{}
                continue
            target=rels[sheet.get(REL)]
            path=posixpath.normpath(target.lstrip('/') if target.startswith('/') else 'xl/'+target)
            links={}
            rp=posixpath.dirname(path)+'/_rels/'+posixpath.basename(path)+'.rels'
            if rp in z.namelist():links={n.get('Id'):n.get('Target') for n in ET.fromstring(z.read(rp))}
            cells={};count=0
            with z.open(path) as stream:
                for _,n in ET.iterparse(stream,events=['end']):
                    if n.tag.endswith('}c'):
                        cell=n.get('r');values=[];value=n.findtext('s:v','',NS);formula=n.findtext('s:f','',NS)
                        if n.get('t')=='s':values.append(strings[int(value)] if value else '')
                        elif n.get('t')=='inlineStr':values.append(''.join(n.find('s:is',NS).itertext()) if n.find('s:is',NS) is not None else '')
                        else:values.append(value)
                        if formula:values.insert(0,formula_link(formula))
                        if any(values) or formula:
                            count+=1
                            if count>MAX_CELLS:raise ValueError('单个工作表超过20万个有内容单元格，请拆分导入')
                            cells[cell]=values
                        n.clear()
                    elif n.tag.endswith('}hyperlink'):
                        ref=n.get('ref','').split(':')[0]
                        url=links.get(n.get(REL),'')
                        if url:cells.setdefault(ref,[]).append(url)
                        n.clear()
            yield meta,cells


def cell_order(address):
    match=re.fullmatch(r'([A-Z]+)([0-9]+)',address or '')
    if not match:return (0,0)
    column=0
    for ch in match[1]:column=column*26+ord(ch)-64
    return int(match[2]),column


def xls_cells(raw,selected):
    import xlrd
    book=xlrd.open_workbook(file_contents=raw,on_demand=True,formatting_info=True)
    try:
        for index in range(book.nsheets):
            sheet=book.sheet_by_index(index);cells={};count=0
            meta={'name':sheet.name,'hidden':sheet.visibility!=0}
            if (selected is None and meta['hidden']) or (selected is not None and meta['name'] not in selected):
                yield meta,{}
                book.unload_sheet(index)
                continue
            for row in range(sheet.nrows):
                for col in range(sheet.row_len(row)):
                    value=sheet.cell_value(row,col)
                    if value not in ('',None):
                        count+=1
                        if count>MAX_CELLS:raise ValueError('单个工作表超过20万个有内容单元格，请拆分导入')
                        cells[xlrd.formula.colname(col)+str(row+1)]=[str(value)]
            for (row,col),link in sheet.hyperlink_map.items():
                if link.url_or_path:cells.setdefault(xlrd.formula.colname(col)+str(row+1),[]).append(link.url_or_path)
            # BIFF8 HYPERLINK with a literal first argument; never evaluate RPN expressions.
            pos=book._sh_abs_posn[index]
            while pos+4<=len(book.mem):
                code,length=struct.unpack_from('<HH',book.mem,pos);data=book.mem[pos+4:pos+4+length];pos+=4+length
                if code==0x0A:break
                if code!=0x0006 or len(data)<26:continue
                row,col=struct.unpack_from('<HH',data,0)
                address=xlrd.formula.colname(col)+str(row+1)
                cells.setdefault(address,[])
                if len(cells)>MAX_CELLS:raise ValueError('单个工作表超过20万个有内容单元格，请拆分导入')
                size=struct.unpack_from('<H',data,20)[0];tokens=data[22:22+size]
                if len(tokens)<7 or tokens[0]!=0x17 or tokens[-4] not in (0x22,0x42,0x62) or tokens[-3] not in (1,2) or tokens[-2:]!=b'\x67\x01':continue
                length,wide=tokens[1],tokens[2]&1
                end=3+length*(2 if wide else 1)
                if end>len(tokens)-4:continue
                url=tokens[3:end].decode('utf-16le' if wide else 'latin1')
                cells[address].append(url)
            yield meta,cells
            book.unload_sheet(index)
    finally:book.release_resources()


def parse_excel(filename,raw,selected=None):
    if len(raw)>MAX_FILE:raise ValueError('Excel文件不能超过20 MB')
    suffix=filename.lower().rsplit('.',1)[-1]
    if suffix not in ('xlsx','xls'):raise ValueError('请选择 .xlsx 或 .xls 文件')
    if selected is not None and (not isinstance(selected,list) or any(not isinstance(s,str) for s in selected)):
        raise ValueError('请选择工作表')
    sheets=[];entries=[];unsupported=[];seen=set();duplicates=0;count=0
    try:
        for meta,cells in (xlsx_cells(raw,selected) if suffix=='xlsx' else xls_cells(raw,selected)):
            sheets.append(meta)
            if (selected is None and meta['hidden']) or (selected is not None and meta['name'] not in selected):continue
            count+=len(cells)
            if count>MAX_CELLS:raise ValueError('所选工作表超过20万个有内容单元格，请分批导入')
            for cell in sorted(cells,key=cell_order):
                # Display text and hyperlink target can represent the same link in one cell.
                local=set()
                for text in dict.fromkeys(cells[cell]):
                    parsed=parse_links(text)
                    for link in parsed['links']:
                        if link in local:continue
                        local.add(link)
                        if link in seen:duplicates+=1;continue
                        seen.add(link);entries.append({'url':link,'sheet':meta['name'],'cell':cell})
                    duplicates+=parsed['duplicates']
                    unsupported.extend({'url':link,'sheet':meta['name'],'cell':cell} for link in parsed['unsupported'])
        if selected is not None and set(selected)-{s['name'] for s in sheets}:raise ValueError('工作表已变化，请重新选择文件')
    except ValueError:raise
    except Exception as exc:raise ValueError('表格无法读取，请检查文件是否损坏或加密') from exc
    return {'sheets':sheets,'entries':entries,'links':[r['url'] for r in entries],'unsupported':unsupported,
            'duplicates':duplicates,'count':len(entries),'cells':count}
