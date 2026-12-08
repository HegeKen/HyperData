import glob
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urlparse

from pymysql import Connection

import config
import OScommon
import sync_roms_from_db as sync_db

RSS_DIR = '/Users/hegeken/Desktop/Codes/mut/rss'

# 基于脚本位置推导项目根目录，兼容任意工作目录
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
DEVICES_DIR = os.path.join(PROJECT_ROOT, 'public', 'data', 'devices')

# roms 表文件列 -> 设备 JSON 的字段名
JSON_FILE_FIELDS = {
	'recovery': 'recovery',
	'fastboot': 'fastboot',
	'ctelecom': 'ctelecom',
	'cmobile': 'cnmobile',
	'cunicom': 'cnunicom',
}

MONTHS = {
	'january': 1, 'february': 2, 'march': 3, 'april': 4,
	'may': 5, 'june': 6, 'july': 7, 'august': 8,
	'september': 9, 'october': 10, 'november': 11, 'december': 12,
}

SECURITY_PATCH_RE = re.compile(r'security patch (?:to|of) ([A-Za-z]+) (\d{4})', re.I)


def now():
	return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def log(message):
	print(f"{now()} [RSS] {message}", flush=True)


def link_filename(link):
	"""从下载链接中取出 ROM 包文件名"""
	if not link:
		return ''
	return unquote(urlparse(link).path.rsplit('/', 1)[-1]).strip()


def parse_pubdate(text):
	"""RSS pubDate -> date，解析失败返回 None"""
	try:
		return parsedate_to_datetime(text).date()
	except (TypeError, ValueError):
		return None


def parse_branch(description):
	"""从更新日志首行判断分支：Weekly -> X，其余 -> F"""
	if re.search(r'New Weekly ', description or '', re.I):
		return 'X'
	return 'F'


def parse_aspatch(description):
	"""从更新日志中提取安全补丁月份，如 'security patch to July 2025' -> 2025-07-01"""
	match = SECURITY_PATCH_RE.search(description or '')
	if not match:
		return None
	month = MONTHS.get(match.group(1).lower())
	if not month:
		return None
	return date(int(match.group(2)), month, 1)


def parse_item(item):
	"""解析单个 RSS item，返回文件名与落库需要的附加信息"""
	filename = link_filename(item.findtext('link'))
	if not filename:
		return None
	description = item.findtext('description') or ''
	return {
		'filename': filename,
		'pub_date': parse_pubdate(item.findtext('pubDate')),
		'branch': parse_branch(description),
		'aspatch': parse_aspatch(description),
	}


def collect_items(rss_dir):
	"""遍历目录下的 XML，按 ROM 包文件名去重"""
	xml_files = sorted(glob.glob(os.path.join(rss_dir, '*.xml')))
	items = {}
	for path in xml_files:
		try:
			root = ET.parse(path).getroot()
		except ET.ParseError as error:
			log(f"XML 解析失败，跳过 {os.path.basename(path)}：{error}")
			continue
		for element in root.iter('item'):
			item = parse_item(element)
			if item:
				items.setdefault(item['filename'], item)
	return xml_files, items


def load_existing_filenames(cursor):
	"""读取库中已有的全部 ROM 包文件名（含 others 中记录的备用包）"""
	cursor.execute(
		"SELECT recovery, fastboot, ctelecom, cmobile, cunicom, others FROM roms")
	filenames = set()
	for row in cursor.fetchall():
		for value in row[:5]:
			if value:
				filenames.add(value)
		if row[5]:
			try:
				filenames.update(json.loads(row[5]))
			except (TypeError, ValueError):
				pass
	return filenames


def is_incremental(filename):
	"""增量包不单独落库"""
	return 'blockota' in filename or filename.startswith('miui-ota-')


def checkpoint_for(filetype, filename):
	"""根据 ROM 类型与运营商选择 roms 表文件名列"""
	if filetype == 'recovery':
		return 'recovery'
	if 'chinatelecom' in filename:
		return 'ctelecom'
	if 'chinaunicom' in filename:
		return 'cunicom'
	if 'chinamobile' in filename:
		return 'cmobile'
	return 'fastboot'


def resolve_rom_type(cursor, device, version, rom_type, bigver):
	"""getData 无法识别的日期式周更版本（如 9.4.1），按库中同设备同类版本补全类型与大版本"""
	if rom_type != 'Unknown':
		return rom_type, bigver
	major = version.split('.')[0]
	cursor.execute(
		"SELECT type, bigver FROM roms WHERE device = %s AND type <> 'Unknown' "
		"AND version LIKE %s ORDER BY id DESC LIMIT 1",
		(device, major + '.%'))
	row = cursor.fetchone()
	if row:
		return row[0], row[1]
	return 'MIUI', bigver


def save_rom(cursor, item, info, dry_run):
	"""按文件名与版本写入 roms 表，返回 insert / filled / others / exists"""
	device, code, android, version, rom_type, bigver, region, tag, zone, _, filetype = info
	filename = item['filename']
	pub_date = item['pub_date']
	aspatch = item['aspatch']
	branch = item['branch'] or 'F'
	# 周更版本沿用库中约定：国内 Dev，海外 GDev
	if branch == 'X' and region:
		tag = 'Dev' if region == 'cn' else 'GDev'

	column = checkpoint_for(filetype, filename)
	date_column = 'beta_date' if filetype == 'recovery' else 'public_date'

	cursor.execute(
		f"SELECT id, {column}, others FROM roms WHERE code = %s AND version = %s "
		"ORDER BY id DESC LIMIT 1",
		(code, version))
	row = cursor.fetchone()
	if row:
		rom_id, existing, others_value = row
		if existing == filename:
			return 'exists'
		if existing:
			# 同一版本已有其它包占用该列，按现有约定放入 others
			others = []
			if others_value:
				try:
					others = list(json.loads(others_value))
				except (TypeError, ValueError):
					others = []
			if filename in others:
				return 'exists'
			others.append(filename)
			if not dry_run:
				cursor.execute(
					"UPDATE roms SET others = %s WHERE id = %s",
					(json.dumps(others), rom_id))
			return 'others'
		assignments = [
			f"{column} = %s",
			f"{date_column} = COALESCE({date_column}, %s)",
			"release_date = COALESCE(release_date, %s)",
		]
		params = [filename, pub_date, pub_date]
		if aspatch:
			assignments.append("aspatch = COALESCE(aspatch, %s)")
			params.append(aspatch)
		params.append(rom_id)
		if not dry_run:
			cursor.execute(
				f"UPDATE roms SET {', '.join(assignments)} WHERE id = %s", params)
		return 'filled'

	if dry_run:
		return 'insert'
	rom_type, bigver = resolve_rom_type(cursor, device, version, rom_type, bigver)
	cursor.execute(
		"INSERT INTO roms (zone, device, code, android, version, type, bigver, region, tag, "
		f"branch, {column}, release_date, insdate, {date_column}, aspatch) "
		"VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
		(zone, device, code, android, version, rom_type, bigver, region, tag,
		 branch, filename, pub_date or date.today(), date.today(), pub_date, aspatch))
	return 'insert'


def build_json_entry(branch, info, item, column):
	"""按分支 table 构建新的 JSON ROM 条目，日期取 RSS"""
	_, _, android, version, _, _, _, _, _, _, _ = info
	table = branch.get('table') or ['os', 'android', 'release', 'aspatch', 'recovery', 'fastboot']
	entry = {}
	for name in table:
		if name == 'os':
			entry[name] = version
		elif name == 'android':
			entry[name] = android
		elif name == 'release':
			entry[name] = item['pub_date'].strftime('%Y-%m-%d') if item['pub_date'] else ''
		elif name == 'aspatch':
			entry[name] = item['aspatch'].strftime('%Y-%m-%d') if item['aspatch'] else ''
		else:
			entry[name] = ''
	field = JSON_FILE_FIELDS[column]
	if field in entry:
		entry[field] = item['filename']
	return entry


def apply_json_change(devdata, info, item, column):
	"""把单个 ROM 写入内存中的设备 JSON，返回 (是否有变更, 是否新增版本)"""
	device, code, android, version, _, _, region, tag, zone, _, _ = info
	branch = sync_db.resolve_branch(devdata, code, tag, version)
	if branch is None:
		branch = OScommon.create_branch(devdata, device, code, tag=tag,
										region=region, zone=zone, branch=item['branch'])
	roms = branch.setdefault('roms', {})
	field = JSON_FILE_FIELDS[column]
	if version in roms:
		if field in (branch.get('table') or []) and not roms[version].get(field):
			roms[version][field] = item['filename']
			return True, False
		return False, False
	# 版本已在其他分支时不重复收录
	if any(version in other.get('roms', {}) for other in devdata.get('branches', [])
			if other is not branch):
		return False, False
	sync_db.insert_rom_sorted(branch, version, build_json_entry(branch, info, item, column))
	OScommon.check_devices_supports(device, android, version, devdata)
	return True, True


def write_json_changes(changes, dry_run):
	"""把落库变更同步到设备 JSON，返回 (写入设备数, 缺文件跳过数)"""
	by_device = {}
	for info, item, column in changes:
		by_device.setdefault(info[0], []).append((info, item, column))
	written = skipped = 0
	for device in sorted(by_device):
		path = os.path.join(DEVICES_DIR, device + '.json')
		if not os.path.exists(path):
			skipped += 1
			log(f"设备 JSON 不存在，跳过 {device}")
			continue
		try:
			with open(path, 'r', encoding='utf-8') as f:
				devdata = json.load(f)
			dirty = False
			new_versions = []
			for info, item, column in by_device[device]:
				changed, is_new = apply_json_change(devdata, info, item, column)
				dirty = dirty or changed
				if is_new:
					new_versions.append(info[3])
			if dirty and not dry_run:
				indent = OScommon.detect_json_indent(path)
				with open(path, 'w', encoding='utf-8', newline='\n') as f:
					json.dump(devdata, f, ensure_ascii=False, indent=indent, sort_keys=False)
				written += 1
				for version in new_versions:
					OScommon.update_index_json(device, devdata, version)
		except Exception as error:
			log(f"写入 {device}.json 失败：{error}")
	return written, skipped


def parse_args(argv):
	"""解析 --dry-run / --rss-dir 参数"""
	dry_run = '--dry-run' in argv
	rss_dir = RSS_DIR
	if '--rss-dir' in argv:
		index = argv.index('--rss-dir')
		if index + 1 < len(argv):
			rss_dir = argv[index + 1]
	return dry_run, rss_dir


def main():
	dry_run, rss_dir = parse_args(sys.argv[1:])
	xml_files, items = collect_items(rss_dir)
	if not items:
		log(f"目录 {rss_dir} 中没有可用的 ROM 包")
		return
	log(f"目录 {rss_dir}：{len(xml_files)} 个 XML，{len(items)} 个 ROM 包（按文件名去重）"
		+ ("（dry-run，不写入数据库和 JSON）" if dry_run else ''))

	connection = Connection(
		user=config.user,
		password=config.password,
		host=config.host,
		port=config.port,
		database=config.database,
	)
	cursor = connection.cursor()
	stats = {'insert': 0, 'filled': 0, 'others': 0, 'exists': 0,
			 'incremental': 0, 'parse_fail': 0}
	json_changes = []
	try:
		existing = load_existing_filenames(cursor)
		log(f"数据库中已存在 {len(set(items) & existing)} 个 ROM 包")
		for filename, item in items.items():
			if is_incremental(filename):
				stats['incremental'] += 1
				continue
			if filename in existing:
				stats['exists'] += 1
				continue
			try:
				info = OScommon.getData(filename)
			except Exception as error:
				stats['parse_fail'] += 1
				log(f"解析异常，跳过 {filename}：{error}")
				continue
			if not isinstance(info, tuple):
				stats['parse_fail'] += 1
				log(f"无法解析，跳过 {filename}")
				continue
			action = save_rom(cursor, item, info, dry_run)
			stats[action] += 1
			if action in ('insert', 'filled'):
				json_changes.append((info, item, checkpoint_for(info[10], filename)))
			if action == 'insert':
				log(f"新增 {info[0]} {info[3]} {info[10]}：{filename}")
			elif action == 'filled':
				log(f"补全 {info[0]} {info[3]} {info[10]}：{filename}")
			elif action == 'others':
				log(f"备用 {info[0]} {info[3]} {info[10]}：{filename}")
		if not dry_run:
			connection.commit()
	except Exception:
		connection.rollback()
		raise
	finally:
		connection.close()

	json_written, json_skipped = write_json_changes(json_changes, dry_run)
	log(f"汇总：新增 {stats['insert']}，补全 {stats['filled']}，"
		f"备用 {stats['others']}，已存在 {stats['exists']}，"
		f"增量包跳过 {stats['incremental']}，无法解析跳过 {stats['parse_fail']}，"
		f"JSON 写入 {json_written} 个设备，缺文件跳过 {json_skipped} 个"
		+ ("（dry-run 未写入）" if dry_run else ''))


if __name__ == '__main__':
	main()
