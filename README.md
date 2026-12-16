# Scholar Reviewer

A small program that collects new research papers for you and lets you go through them one at a time:
**Interested / Maybe / Reject**, with notes and priorities.

Papers come from two places:

- **Your Google Scholar alert emails** in Gmail ("new articles by …", "new citations to …", "related research", saved searches).
  The program only *reads* them; it never changes, moves or marks anything in your mailbox.
- **Researchers you follow** on the program's ⚙ Settings page: their new papers and/or papers citing them, from OpenAlex
  (a free, open catalogue of research papers). This part needs no Gmail at all.

Everything runs on your own computer. Your papers and decisions are stored in one file, `scholar.db`, in this folder.

---

## What you need

- **Linux, macOS or Windows.**
- **Python 3.9 or newer.** Check with `python3 --version` (Windows: `py --version`). Nothing else to install: the program uses only Python's built-in libraries.
  On Windows, get it from <https://www.python.org/downloads/> and tick **Add python.exe to PATH** during setup.
- **A Gmail account that receives Google Scholar alerts** (optional, but that's the main source of papers).
- **A free OpenAlex account** (for full abstracts and for following researchers).

---

## Setup (about 10 minutes, once)

### 1. Download

Either download it from GitHub: open <https://github.com/iliamark/scholar-reviewer>, click **Code → Download ZIP**,
and unzip it somewhere you'll keep it (you get a folder `scholar-reviewer-main`; rename it to `scholar-reviewer` if you like).
Or, with git:

```bash
git clone https://github.com/iliamark/scholar-reviewer.git
```

If someone sent you `scholar-reviewer.zip`, just unzip that. Then open a terminal in the folder:

```bash
cd ~/scholar-reviewer
```

### 2. Create your settings file

```bash
cp config.example.ini config.ini
chmod 600 config.ini
```

On Windows, open a Command Prompt in the folder (type `cmd` in the Explorer address bar) and run
`copy config.example.ini config.ini`, or just copy the file in Explorer and rename the copy.

`config.ini` holds your passwords and keys. Keep it private and never share it.

### 3. Connect Gmail with an app password

An *app password* is a separate 16-letter password that lets this program read your mail, without your real
Google password and without any sign-in screens. It keeps working until you delete it or change your Google password.

1. Your Google account needs **2-Step Verification** turned on: <https://myaccount.google.com/signinoptions/two-step-verification>
2. Go to <https://myaccount.google.com/apppasswords>, type a name such as `Scholar reviewer`, and click **Create**.
3. Google shows a 16-letter password (like `abcd efgh ijkl mnop`). Copy it.
4. Open `config.ini` in a text editor and fill in the `[gmail]` section:

   ```ini
   [gmail]
   user = your.address@gmail.com
   app_password = abcd efgh ijkl mnop
   ```

   Spaces in the app password are fine. No quotes.

No Gmail, or no Scholar alerts? Skip this step and use **⚙ Settings → follow researchers** instead (step 6).

### 4. Get an OpenAlex API key (free)

The program uses OpenAlex to find full abstracts (Scholar emails only contain a short snippet) and to follow researchers.
Without a key, OpenAlex only allows a tiny daily budget shared by everyone on your network.

1. Create a free account and get your API key: <https://help.openalex.org/api/authentication>
2. Put it in `config.ini`:

   ```ini
   [abstracts]
   openalex_api_key = your-key-here
   ```

### 5. Start it

```bash
python3 scholar.py review
```

On Windows, double-click **`start.bat`** (or run `py scholar.py review`).

Your browser opens **<http://127.0.0.1:8766>**. Keep the terminal open while you use it (Ctrl+C stops it).

**First time with Gmail:** click **IMPORT ALL SCHOLAR ALERTS**. It reads all your past Scholar alert emails; with a big
backlog this can take a few minutes, and you can start reviewing while it runs. Then click
**RETRIEVE FULL ABSTRACTS** (this one can take a while; it pauses politely between requests).

After that, use **SCAN SCHOLAR EMAILS** whenever you want to check for new alerts. While the program is running it also
does this by itself once a day after 07:00 (change `daily_time` in `config.ini`).

### 6. Follow researchers (optional)

Click **⚙ Settings** (top right). Search for a name, check the institution and topics (several people often share a
name), and click **Follow**. For each person choose:

- **Their papers** and/or **Papers citing them**
- **Published since**: only papers from this date on. Click **How many?** first: well-known researchers can have
  thousands of citing papers a year, so start with a recent date.

Then click **Import from followed researchers now**. Each import adds at most 1,000 papers per person and kind.

### 7. Start automatically (optional: Linux desktops and Windows)

```bash
bash install.sh
```

This starts the program in the background now and at every login, and adds **Scholar Reviewer** to your app menu and a
desktop icon. Open <http://127.0.0.1:8766> (or click the icon) whenever you want to review.

**Windows:** double-click **`install-windows.bat`**. It starts the program in the background now and at every login
(no console window) and puts a **Scholar Reviewer** icon on your desktop. Messages go to `server.log` in this folder.
To undo it, delete the two "Scholar Reviewer" shortcuts: the one on the desktop and the one in the Startup folder
(type `shell:startup` in the Explorer address bar).

On macOS, just run `python3 scholar.py review` when you want to use it.

---

## Reviewing papers

Each paper shows its title, authors, abstract, and **Why it's here**: which alert or followed researcher brought it in.
Names are in violet; a researcher's **own new paper** shows their name in **pulsing red**, both there and in the author line.

| Key | Action |
|---|---|
| **1** / **2** / **3** | Interested / Maybe / Reject (and go to the next paper) |
| **R** / **F** (or ← / →) | Back / forward |
| **E** (or O) | Open the paper in a new tab |
| **A** | Show the whole abstract / back to the short box (drag the box's corner to change its size) |
| **M** | Show / hide the Scholar emails that mentioned it |
| **Esc** | Leave the Notes box (so the keys work again) |

These are the defaults: change them, or add more keys per action, under **⚙ Settings → Keyboard shortcuts**.

**Match:** once you have marked at least 5 papers Interested, a small model learns from your decisions and shows how
well each paper fits, e.g. **🎯 top 3% match** (among the 3% of papers most like the ones you liked). Choose
**Best match first** in the sort menu to see the most promising papers first. It learns from the title, abstract,
authors and why the paper is here, runs entirely on your computer, and retrains itself every few decisions and after
each import (or run `python3 scholar.py train`).

Pick a Priority and write Notes *before* pressing 1/2/3. Use the dropdowns at the top to see Interested, Maybe,
Not interested or all papers. Going back to a paper you already decided shows your decision as a glowing button.

---

## Good to know

- **Your data** is all in `scholar.db`. To back it up while the program runs:
  `sqlite3 scholar.db ".backup scholar-backup.db"` (or copy the file while it is stopped).
- **Privacy:** Gmail is only read. Paper titles, DOIs and researcher names are sent to OpenAlex and arXiv to look up
  abstracts and papers; nothing else leaves your computer.
- **The papers page only shows what was loaded:** after an import, click **Refresh papers** (or reload the page).

### If something doesn't work

| Problem | Fix |
|---|---|
| "Gmail did not accept the app password" | Check `user` and `app_password` in `config.ini`, or create a new app password. |
| "Gmail is not set up" | Fill in the `[gmail]` section (step 3), then reload the page. |
| Abstracts or follows stop with "rate limited" / HTTP 429 | Add your OpenAlex key (step 4). With a key the daily budget is large; if it still runs out, it continues the next day. |
| "Port 8766 is busy" | Something else uses that port. Set another one under `[review]`, e.g. `port = 8767`, and open that address instead. |
| Keyboard shortcuts do nothing | Click on the paper first. Browser extensions that grab keys (e.g. Vimium) must be turned off for this page. |
| Page looks out of date | Reload it (F5). |
| Something else | Look at the last lines of `server.log` in this folder. |

Command-line versions of the buttons (Windows: `py` instead of `python3`): `python3 scholar.py scan`, `follows`, `abstracts`, `train`, `status`.

## Files

| File | What it is |
|---|---|
| `scholar.py` | The program |
| `reviewer.html`, `settings.html` | The two pages |
| `config.example.ini` | Settings template (copy to `config.ini`) |
| `launch.sh`, `install.sh` | Start script and optional Linux auto-start installer |
| `start.bat`, `install-windows.bat` (+ `.ps1`) | The same for Windows |
| `scholar.db` | Created on first run: your papers and decisions |

## License

MIT, see [LICENSE](LICENSE). Free to use, change and share.
