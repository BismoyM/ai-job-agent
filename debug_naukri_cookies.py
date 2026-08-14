#!/usr/bin/env python3
"""
Extract Naukri session cookies from the Chrome profile via browser_cookie3,
then inject them into a fresh Selenium session to test if we can access
the Naukri jobapi with authentication.
"""
import os, sys, time, json, re, tempfile, shutil
sys.path.insert(0, os.path.dirname(__file__))

# Step 1: Extract cookies from the NAUKRI profile
PROFILE_DIR = os.path.abspath("chrome_profiles/naukri")
print(f"Profile dir: {PROFILE_DIR}", flush=True)

naukri_cookies = []
try:
    import browser_cookie3
    # Point browser_cookie3 to the naukri-specific profile
    # browser_cookie3 uses the default Chrome profile; we need to specify our profile
    # Use the low-level cookie reader directly
    import sqlite3, shutil, tempfile
    cookie_db = os.path.join(PROFILE_DIR, "Default", "Cookies")
    if not os.path.exists(cookie_db):
        cookie_db = os.path.join(PROFILE_DIR, "Default", "Network", "Cookies")

    print(f"Cookie DB: {cookie_db}", flush=True)
    print(f"Cookie DB exists: {os.path.exists(cookie_db)}", flush=True)

    # Copy to temp to avoid lock
    tmpdb = tempfile.mktemp(suffix=".db")
    shutil.copy2(cookie_db, tmpdb)

    conn = sqlite3.connect(tmpdb)
    cur = conn.cursor()
    cur.execute("SELECT host_key, name, value, encrypted_value, path, expires_utc, is_secure FROM cookies WHERE host_key LIKE '%naukri%'")
    rows = cur.fetchall()
    conn.close()
    os.unlink(tmpdb)

    print(f"Total naukri cookies: {len(rows)}", flush=True)

    # Try to decrypt via browser_cookie3's macOS decryption
    from browser_cookie3 import _decrypt_chrome_cookies_on_mac
    import keyring

    # Get the Chrome Safe Storage key from macOS Keychain
    try:
        key_password = keyring.get_password("Chrome Safe Storage", "Chrome")
        print(f"Keychain key: {'found' if key_password else 'not found'}", flush=True)
    except Exception as e:
        print(f"Keychain error: {e}", flush=True)
        key_password = None

except Exception as e:
    print(f"Error: {e}", flush=True)

# Step 2: Use browser_cookie3 to get cookies directly
print("\n--- Using browser_cookie3 directly ---", flush=True)
try:
    import browser_cookie3
    cookies = browser_cookie3.chrome(domain_name='.naukri.com')
    naukri_cookies = list(cookies)
    print(f"Got {len(naukri_cookies)} naukri cookies from default Chrome profile", flush=True)
    for c in naukri_cookies[:10]:
        print(f"  {c.name} = {str(c.value)[:30]}")
except Exception as e:
    print(f"browser_cookie3 error: {e}", flush=True)

# Step 3: Also try with the naukri profile specifically
print("\n--- Using naukri profile ---", flush=True)
try:
    from Cryptodome.Cipher import AES
    from Cryptodome.Protocol.KDF import PBKDF2
    import subprocess, sqlite3, shutil, tempfile, struct

    # Get key from macOS Keychain via security command
    result = subprocess.run(
        ["security", "find-generic-password", "-a", "Chrome", "-s", "Chrome Safe Storage", "-w"],
        capture_output=True, text=True, timeout=10
    )
    if result.returncode == 0:
        keychain_password = result.stdout.strip()
        print(f"Got keychain password: {keychain_password[:5]}...", flush=True)

        # Derive AES key: PBKDF2-HMAC-SHA1
        salt = b'saltysalt'
        key = PBKDF2(keychain_password.encode(), salt, dkLen=16, count=1003)
        print(f"Derived AES key: {key.hex()}", flush=True)

        # Read cookies from naukri profile
        cookie_db = os.path.join(PROFILE_DIR, "Default", "Cookies")
        if not os.path.exists(cookie_db):
            cookie_db = os.path.join(PROFILE_DIR, "Default", "Network", "Cookies")

        tmpdb = tempfile.mktemp(suffix=".db")
        shutil.copy2(cookie_db, tmpdb)
        conn = sqlite3.connect(tmpdb)
        cur = conn.cursor()
        cur.execute("SELECT host_key, name, value, encrypted_value, path, expires_utc, is_secure FROM cookies WHERE host_key LIKE '%naukri%'")
        rows = cur.fetchall()
        conn.close()
        os.unlink(tmpdb)

        print(f"Decrypting {len(rows)} cookies...", flush=True)
        decrypted = {}
        for host, name, value, enc_val, path, expires, secure in rows:
            if enc_val and enc_val[:3] == b'v10':
                # Decrypt AES-128-CBC
                enc_data = enc_val[3:]  # Remove v10 prefix
                iv = b' ' * 16
                cipher = AES.new(key, AES.MODE_CBC, iv)
                try:
                    decrypted_val = cipher.decrypt(enc_data)
                    # Remove PKCS7 padding
                    pad_len = decrypted_val[-1]
                    if isinstance(pad_len, int) and 1 <= pad_len <= 16:
                        decrypted_val = decrypted_val[:-pad_len]
                    decrypted_val = decrypted_val.decode('utf-8', errors='replace')
                    decrypted[name] = decrypted_val
                    print(f"  ✓ {host} | {name} = {decrypted_val[:30]}")
                except Exception as ex:
                    print(f"  ✗ {host} | {name}: decrypt error: {ex}")
            elif value:
                decrypted[name] = value
                print(f"  plain: {host} | {name} = {value[:30]}")

        print(f"\nDecrypted {len(decrypted)} cookies")

        # Save to file for use in scraper
        with open("/tmp/naukri_cookies.json", "w") as f:
            json.dump(decrypted, f)
        print("Saved to /tmp/naukri_cookies.json")

    else:
        print(f"Keychain lookup failed: {result.stderr}", flush=True)

except Exception as e:
    import traceback
    traceback.print_exc()
    print(f"Decryption error: {e}", flush=True)
