# Notion Image Downloader

A general-purpose Python script to download images from any public Notion page.

## Features
- Works on any **public Notion page** (no API keys needed)
- **Expands toggles** and **lazy-loads content** with Selenium
- Downloads **all images** on the page
- Optional **grouping by nearest heading**
- Optional **database page following** for linked subpages
- Supports **Chrome** or **Edge**, headless mode, and custom driver paths

## Installation
```bash
pip install -r requirements.txt
```

## Usage
```bash
python notion_image_downloader.py --url "https://www.notion.so/your-page" --output images
```

### Group by headings
```bash
python notion_image_downloader.py --url <URL> --group headings --heading-min-level 2
```

### Follow database-linked pages
```bash
python notion_image_downloader.py --url <URL> --follow-database-pages --max-db-pages 30
```

## Notes
- Only scrape pages you have permission to download.
- Increase `--scroll-passes`, `--scroll-pause`, or `--extra-wait` for very large pages.

## License
MIT