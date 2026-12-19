import os
import re
import json
import zipfile
import io
import urllib.request
import argparse
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

# ==========================================
# Configuration Constants
# ==========================================
# Read from environment variables (set by GitHub Actions), fallback to defaults for local execution
MIN_VERSION = os.environ.get("MIN_VERSION", "1.21.4")

MAX_VERSION = os.environ.get("MAX_VERSION", None)
if MAX_VERSION in ("None", ""):
    MAX_VERSION = None

# False: only include vb.item.* and vb.entity.* entries in the lang files.
# True: also copy in vanilla item.minecraft.* / block.minecraft.* / entity.minecraft.* keys.
COPY_MOJANG_LANG = False

# API and CDN URLs
VERSION_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
RESOURCES_CDN_URL = "https://resources.download.minecraft.net"

# ==========================================
# Version Parsing and Helpers
# ==========================================
def parse_version(v_str):
    """Parses a version string into a list of integers (e.g. '1.20.5' -> [1, 20, 5])"""
    cleaned = re.sub(r'[^0-9.]', '', v_str)
    return [int(x) for x in cleaned.split('.') if x]

def resolve_mappings_dir(custom_path=None):
    """Resolves the path to the Mappings repository mappings/ directory."""
    if custom_path:
        p = Path(custom_path)
        if p.exists():
            print(f"Using mappings directory from argument: {p}")
            return p
    env_dir = os.environ.get("MAPPINGS_DIR")
    if env_dir:
        print(f"Using MAPPINGS_DIR from environment: {env_dir}")
        return Path(env_dir)
    
    # Try common local development/CI layout paths
    project_root = Path(__file__).resolve().parents[2]
    candidates = [
        project_root.parent / "Mappings" / "mappings",
        project_root / "Mappings" / "mappings"
    ]
    for cand in candidates:
        if cand.exists():
            print(f"Discovered Mappings directory: {cand}")
            return cand
            
    # Default fallback
    print(f"Defaulting to mappings path candidate: {candidates[0]}")
    return candidates[0]

def parse_materials(materials_dict):
    """Parses diff 'materials' entries, sorted longest-match-first."""
    parsed = []
    for name, value in materials_dict.items():
        if isinstance(value, str):
            to_val = value
            replaced_words = {}
        else:
            to_val = value.get("to")
            replaced_words = value.get("words", {})
        if not name or not to_val:
            continue
        parsed.append((name.split("_"), to_val, replaced_words))
    parsed.sort(key=lambda entry: len(entry[0]), reverse=True)
    return parsed

def swap_material(identifier, parsed_materials):
    """Applies whole-word material swaps matching ViaVersion/Mappings MaterialSwaps."""
    base = identifier.split('[', 1)[0]
    words = []
    separators = []
    start = 0
    for i, ch in enumerate(base):
        if ch in ('_', '.', '/', ':'):
            words.append(base[start:i])
            separators.append(ch)
            start = i + 1
    words.append(base[start:])

    match = None
    for mat_words, to_val, replaced_words in parsed_materials:
        if match is not None and len(mat_words) < len(match[0]):
            break
        m_len = len(mat_words)
        found = any(words[i:i + m_len] == mat_words for i in range(len(words) - m_len + 1))
        if not found:
            continue
        if match is not None:
            return None  # Ambiguous
        match = (mat_words, to_val, replaced_words)

    if match is None:
        return None

    mat_words, to_val, replaced_words = match
    m_len = len(mat_words)
    out = []
    i = 0
    n_words = len(words)
    while i < n_words:
        if i <= n_words - m_len and words[i:i + m_len] == mat_words:
            out.append(to_val)
            i += m_len
        else:
            w = words[i]
            out.append(replaced_words.get(w, w))
            i += 1
        if i < n_words:
            out.append(separators[i - 1])
    return "".join(out)

# ==========================================
# Phase A: Discovering Backported Assets
# ==========================================
def discover_backported_ids(mappings_dir, min_ver_str, max_ver_str):
    """Scans diff mappings and returns a tuple of (item_ids, entity_ids, resolved_max_version)"""
    diff_dir = mappings_dir / "diff"
    if not diff_dir.exists():
        raise FileNotFoundError(f"Diff directory does not exist: {diff_dir}")
        
    min_ver = parse_version(min_ver_str)
    max_ver = parse_version(max_ver_str) if max_ver_str else None
    
    # First, list all versions to find the highest if auto-detecting
    all_versions = []
    for filename in os.listdir(diff_dir):
        m = re.match(r'mapping-(.+)to(.+)\.json', filename)
        if m:
            v_from_str, v_to_str = m.groups()
            try:
                all_versions.append((v_from_str, parse_version(v_from_str)))
                all_versions.append((v_to_str, parse_version(v_to_str)))
            except ValueError:
                continue
                
    if not all_versions:
        raise ValueError(f"No valid mapping diff files found in {diff_dir}")
        
    # Find highest mapped version in diffs
    all_versions.sort(key=lambda x: x[1])
    highest_ver_str, highest_ver = all_versions[-1]
    
    resolved_max_ver = max_ver if max_ver else highest_ver
    resolved_max_ver_str = max_ver_str if max_ver_str else highest_ver_str
    
    if resolved_max_ver < min_ver:
        raise ValueError(
            f"MAX_VERSION ({resolved_max_ver_str}) must be greater than "
            f"MIN_VERSION ({min_ver_str}). Please check your configuration."
        )
    
    item_ids = set()
    entity_ids = set()
    custom_model_data_ids = set()  # Items that have a custom_model_data number assigned
    
    # Process files matching within range
    for filename in os.listdir(diff_dir):
        m = re.match(r'mapping-(.+)to(.+)\.json', filename)
        if m:
            v_from_str, v_to_str = m.groups()
            try:
                v_from = parse_version(v_from_str)
                v_to = parse_version(v_to_str)
            except ValueError:
                continue
                
            # Only process new-to-old (backwards) diffs
            if (v_from > v_to and
                v_from >= min_ver and v_from <= resolved_max_ver and
                v_to >= min_ver and v_to <= resolved_max_ver):
                file_path = diff_dir / filename
                with open(file_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    
                    # Extract items
                    for k in data.get("items", {}).keys():
                        k_clean = k.split('[')[0] if '[' in k else k
                        item_ids.add(k_clean)
                        
                    # Extract entities
                    diff_entities = set(data.get("entities", {}).keys())
                    entity_ids.update(diff_entities)

                    # Expand materials swaps against full version registries for entities
                    # not listed explicitly under diff["entities"] (e.g. poplar_boat -> birch_boat)
                    from_file = mappings_dir / f"mapping-{v_from_str}.json"
                    to_file = mappings_dir / f"mapping-{v_to_str}.json"
                    if from_file.exists() and to_file.exists():
                        with open(from_file, 'r', encoding='utf-8') as ff:
                            from_entities = json.load(ff).get("entities", [])
                        with open(to_file, 'r', encoding='utf-8') as tf:
                            to_entities = set(json.load(tf).get("entities", []))

                        materials_dict = data.get("materials")
                        if materials_dict:
                            parsed_materials = parse_materials(materials_dict)
                            for eid in from_entities:
                                if eid not in to_entities and eid not in diff_entities:
                                    swapped = swap_material(eid, parsed_materials)
                                    if swapped and swapped in to_entities:
                                        entity_ids.add(eid)

                        unhandled = (set(from_entities) - to_entities) - entity_ids
                        if unhandled:
                            print(f"Warning: {filename} has unhandled new entities: {sorted(unhandled)}")
                        
                    # Extract items that have a custom_model_data number assigned —
                    # these are genuinely new items, not just vanilla renames
                    for k in data.get("custom_model_data", {}).keys():
                        custom_model_data_ids.add(k)
                        
    return item_ids, entity_ids, custom_model_data_ids, resolved_max_ver_str

# ==========================================
# Phase B: Retrieving Translations from Mojang
# ==========================================
def fetch_json(url):
    """Helper to fetch JSON from a URL with standard user agent."""
    req = urllib.request.Request(
        url, 
        headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    )
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read().decode('utf-8'))

def resolve_mojang_version(version_str, manifest=None):
    """Locates the metadata URL for the target Mojang version.
    
    Matches the target version (e.g. '26.3') against the Mojang manifest,
    first by exact ID, then by release prefix, then by snapshot prefix.
    """
    if manifest is None:
        print("Fetching Mojang version manifest...")
        manifest = fetch_json(VERSION_MANIFEST_URL)
    
    # Exact match first
    for v in manifest['versions']:
        if v['id'] == version_str:
            return v['id'], v['url']

    # Prefix match preferring releases over snapshots (e.g. '26.3' matches '26.3' release or '26.3.1')
    for v in manifest['versions']:
        if v.get('type') == 'release' and (v['id'] == version_str or v['id'].startswith(f"{version_str}.") or v['id'].startswith(f"{version_str}-")):
            return v['id'], v['url']

    # Prefix match for snapshots/previews
    for v in manifest['versions']:
        if v['id'] == version_str or v['id'].startswith(f"{version_str}.") or v['id'].startswith(f"{version_str}-"):
            return v['id'], v['url']

    raise ValueError(
        f"Mojang version matching '{version_str}' not found in manifest. "
        f"Check that MAX_VERSION corresponds to a real Mojang release."
    )

def extract_en_us(client_jar_url):
    """Downloads Mojang's client JAR and extracts en_us.json."""
    print(f"Downloading client JAR to extract en_us.json ({client_jar_url})...")
    req = urllib.request.Request(
        client_jar_url, 
        headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    )
    with urllib.request.urlopen(req) as r:
        jar_data = r.read()
        
    print("Extracting assets/minecraft/lang/en_us.json from client JAR...")
    with zipfile.ZipFile(io.BytesIO(jar_data)) as z:
        with z.open('assets/minecraft/lang/en_us.json') as f:
            return json.loads(f.read().decode('utf-8'))

def load_en_us(version_id, version_meta, cache_dir):
    """Loads en_us.json for a Mojang version from cache or its client JAR."""
    en_us_cache = cache_dir / version_id / "en_us.json"
    if en_us_cache.exists():
        try:
            with open(en_us_cache, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass

    try:
        client_jar_url = version_meta['downloads']['client']['url']
        en_us_translations = extract_en_us(client_jar_url)
        en_us_cache.parent.mkdir(parents=True, exist_ok=True)
        with open(en_us_cache, 'w', encoding='utf-8') as f:
            json.dump(en_us_translations, f, ensure_ascii=False)
        return en_us_translations
    except Exception as e:
        print(f"Warning: Could not fetch/extract en_us.json for {version_id}: {e}")
        return {}

def download_lang_file(lang_key, obj_info, version_id, cache_dir):
    """Downloads a single translation file from Mojang CDN, or returns from cache."""
    lang_code = lang_key.split('/')[-1].replace('.json', '')
    cache_file = cache_dir / version_id / f"{lang_code}.json"
    
    if cache_file.exists():
        try:
            with open(cache_file, 'r', encoding='utf-8') as f:
                return lang_code, json.load(f)
        except Exception:
            pass  # Fallback to downloading if cache read fails
            
    h = obj_info['hash']
    first_two = h[:2]
    url = f"{RESOURCES_CDN_URL}/{first_two}/{h}"
    
    try:
        req = urllib.request.Request(
            url, 
            headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            content = r.read().decode('utf-8')
            data = json.loads(content)
            
        # Write to cache
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        with open(cache_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
            
        return lang_code, data
    except Exception as e:
        print(f"Error downloading language file for '{lang_code}': {e}")
        return lang_code, None

def download_all_languages(asset_index, version_id, cache_dir):
    """Concurrent download of all non-English translation files."""
    lang_objects = {
        k: v for k, v in asset_index['objects'].items() 
        if k.startswith('minecraft/lang/') and k.endswith('.json')
    }
    print(f"Found {len(lang_objects)} language files in Mojang asset index.")
    
    langs_data = {}
    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = {
            executor.submit(download_lang_file, k, v, version_id, cache_dir): k 
            for k, v in lang_objects.items()
        }
        for fut in futures:
            lang_code, data = fut.result()
            if data:
                langs_data[lang_code] = data
                
    return langs_data

# ==========================================
# Phase C: Remapping and Safe Write/Merge
# ==========================================
def format_music_disc(item_id, disc_prefix, translations, lang_code):
    """Formats music disc items into '<Disc> <Track>' and extracts song metadata.
    
    In en_ud (upside-down), artist and song are inverted ('<Track> - <Artist>'),
    and word order is reversed so reading upside-down retains 'Music Disc <Track>'.
    """
    desc_key = f"item.minecraft.{item_id}.desc"
    desc_val = translations.get(desc_key)
    song_name = item_id.replace("music_disc_", "")
    song_key = f"jukebox_song.minecraft.{song_name}"
    song_val = translations.get(song_key)
    # 26.4+ removed item.minecraft.music_disc_*.desc upstream in favor of jukebox_song.minecraft.*
    song_desc = desc_val or song_val
    
    if song_desc and " - " in song_desc:
        artist_first = (lang_code.lower() != "en_ud")
        track_title = song_desc.split(" - ", 1)[1 if artist_first else 0].strip()
    elif song_desc:
        track_title = song_desc.strip()
    else:
        track_title = song_name.replace("_", " ").title()

    full_name = f"{track_title} {disc_prefix}" if lang_code.lower() == "en_ud" else f"{disc_prefix} {track_title}"
    
    entries = {f"vb.item.{item_id}": full_name}
    if desc_val:
        entries[desc_key] = desc_val
        
    if song_val:
        entries[song_key] = song_val
        
    return entries

def map_and_write_root(project_root, item_ids, entity_ids, langs_data, extra_keys=()):
    """Maps items/entities and writes translations to root assets/minecraft/lang/."""
    output_dir = project_root / "assets" / "minecraft" / "lang"
    output_dir.mkdir(parents=True, exist_ok=True)
    
    print(f"Writing root translation files ({len(item_ids)} items, {len(entity_ids)} entities) to {output_dir}...")
    
    mapped_count = 0
    for lang_code, translations in langs_data.items():
        mapped = {}
        
        # Extra non-item/non-entity keys discovered between MIN_VERSION and MAX_VERSION
        # (paintings and biomes)
        for ek in extra_keys:
            if ek in translations:
                mapped[ek] = translations[ek]

        # Discover camp map variants from translations (e.g. filled_map.birch_forest_camp_map -> birch_forest_camp_map)
        camp_map_ids = set()
        for mk in translations.keys():
            if mk.startswith("filled_map.") and (mk.endswith("_camp_map") or mk.endswith("_abandoned_camp")):
                camp_map_ids.add(mk.split(".", 1)[1])

        # Base items from custom_model_data and camp map variants
        all_item_ids = set(item_ids) | camp_map_ids
        
        # Map item/block/map IDs
        for item_id in sorted(all_item_ids):
            item_key = f"item.minecraft.{item_id}"
            block_key = f"block.minecraft.{item_id}"
            map_key = f"filled_map.{item_id}"
            entity_key = f"entity.minecraft.{item_id}"
            
            translation_val = None
            matched_key = None
            if item_key in translations:
                translation_val = translations[item_key]
                matched_key = item_key
            elif block_key in translations:
                translation_val = translations[block_key]
                matched_key = block_key
            elif map_key in translations:
                translation_val = translations[map_key]
                matched_key = map_key
            elif entity_key in translations:
                translation_val = translations[entity_key]
                matched_key = entity_key
                
            if translation_val is not None:
                if item_id.startswith("music_disc_"):
                    mapped.update(format_music_disc(item_id, translation_val, translations, lang_code))
                else:
                    mapped[f"vb.item.{item_id}"] = translation_val
                    if COPY_MOJANG_LANG:
                        mapped[matched_key] = translation_val
                
        # Map entity IDs
        for entity_id in sorted(entity_ids):
            entity_key = f"entity.minecraft.{entity_id}"
            translation_val = None
            if entity_key in translations:
                translation_val = translations[entity_key]
            elif f"item.minecraft.{entity_id}" in translations:
                translation_val = translations[f"item.minecraft.{entity_id}"]
            elif f"block.minecraft.{entity_id}" in translations:
                translation_val = translations[f"block.minecraft.{entity_id}"]
                
            if translation_val is not None:
                mapped[f"vb.entity.{entity_id}"] = translation_val
                if COPY_MOJANG_LANG:
                    mapped[entity_key] = translation_val
                
        if not mapped:
            continue
            
        out_file = output_dir / f"{lang_code.lower()}.json"
        
        # Write mapped translations with 4-space indent
        with open(out_file, 'w', encoding='utf-8') as f:
            json.dump(mapped, f, indent=4, ensure_ascii=False)
            f.write('\n')
        mapped_count += 1
        
    print(f"Finished writing {mapped_count} translation files to {output_dir}.")

# ==========================================
# Main Execution Flow
# ==========================================
def main():
    parser = argparse.ArgumentParser(description="Generate translation files for ViaBackwards-Plus")
    parser.add_argument("--min-version", default=MIN_VERSION, help="Minimum Minecraft version (default: 1.21.4)")
    parser.add_argument("--max-version", default=MAX_VERSION, help="Maximum Minecraft version (default: auto-detect from mappings)")
    parser.add_argument("--mappings-dir", default=None, help="Path to Mappings repository mappings/ directory")
    args = parser.parse_args()

    min_ver = args.min_version if args.min_version not in (None, "", "None") else "1.21.4"
    max_ver = args.max_version if args.max_version not in (None, "", "None") else None

    # Resolve project root and paths
    project_root = Path(__file__).resolve().parents[2]
    mappings_dir = resolve_mappings_dir(args.mappings_dir)
    cache_dir = project_root / ".cache" / "lang"
    
    # 1. Discover backported assets and resolve max version
    print("--- Phase 1: Resolving Version Range from Mappings ---")
    _, entity_ids, custom_model_data_ids, resolved_max_ver = discover_backported_ids(mappings_dir, min_ver, max_ver)
    print(f"Resolved target Minecraft version: {resolved_max_ver}")
    print(f"Found {len(custom_model_data_ids)} custom_model_data items and {len(entity_ids)} entities across version range.")
    
    # 2. Retrieve Mojang version details and assets
    print("\n--- Phase 2: Resolving Mojang Translations ---")
    print("Fetching Mojang version manifest...")
    manifest = fetch_json(VERSION_MANIFEST_URL)

    version_id, version_url = resolve_mojang_version(resolved_max_ver, manifest=manifest)
    print(f"Resolved Mojang translation source version: {version_id}")
    version_meta = fetch_json(version_url)

    min_version_id, min_version_url = resolve_mojang_version(min_ver, manifest=manifest)
    print(f"Resolved Mojang baseline version: {min_version_id}")
    min_version_meta = fetch_json(min_version_url)
    
    # Download all translations (English from JAR, others from CDN)
    langs_data = {}
    
    # A. English (en_us) from Client JAR or cache
    max_en_us = load_en_us(version_id, version_meta, cache_dir)
    if max_en_us:
        langs_data['en_us'] = max_en_us

    min_en_us = load_en_us(min_version_id, min_version_meta, cache_dir)
    if max_en_us and min_en_us:
        new_paintings = sorted(k for k in max_en_us if k.startswith("painting.minecraft.") and k not in min_en_us)
        new_biomes = sorted(k for k in max_en_us if k.startswith("biome.minecraft.") and k not in min_en_us)
        extra_keys = new_paintings + new_biomes
        print(f"Discovered {len(new_paintings)} painting keys and {len(new_biomes)} biome keys between {min_version_id} and {version_id}.")
    else:
        extra_keys = []
        
    # B. Other languages from asset index
    asset_index_url = version_meta['assetIndex']['url']
    asset_index = fetch_json(asset_index_url)
    
    non_english_langs = download_all_languages(asset_index, version_id, cache_dir)
    langs_data.update(non_english_langs)
    
    # 3. Remap keys and write to root assets/minecraft/lang/
    print("\n--- Phase 3: Remapping & Writing to Root Lang Directory ---")
    map_and_write_root(project_root, custom_model_data_ids, entity_ids, langs_data, extra_keys)
            
    print("\nGeneration process complete!")

if __name__ == "__main__":
    main()

