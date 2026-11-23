"""Clearly fictitious vendors (names, tax ids, addresses on reserved .example domains).

KNOWN_VENDORS must stay in sync with config/known-vendors.json (a test checks it). The two
UNKNOWN_VENDORS are deliberately absent from that list.
"""

from __future__ import annotations

from .invoice_spec_and_formatting import Vendor

KNOWN_VENDORS: tuple[Vendor, ...] = (
    Vendor("Northwind Office Supplies", "TH0105551234567", "Tax ID", "USD",
           ("88/12 Example Road, Suite 4", "Springfield Business Park"),
           "northwind-office.example", "NW-2026-{n:04d}",
           ("A4 copy paper, 80 gsm (box of 5 reams)", "Ballpoint pens, blue (pack of 50)",
            "Stapler, heavy duty", "Desk organiser, mesh", "Whiteboard markers (set of 8)",
            "Archive boxes (pack of 10)", "Laser toner cartridge, black",
            "Sticky notes 76x76 (12 pads)", "Ergonomic footrest", "Label printer tape 12 mm",
            "Ring binders A4 (pack of 10)", "Desk lamp LED"), "us", True),
    Vendor("Acme Paper Goods Inc", "US-12-3456789", "EIN", "USD",
           ("1400 Sample Avenue", "Riverside, ST 00000"),
           "acme-paper.example", "INV{n:06d}",
           ("Kraft paper roll 50 m", "Envelopes C5 (box of 500)",
            "Cardstock 250 gsm (100 sheets)", "Tissue paper, white (ream)",
            "Printed letterhead (1000)", "Business cards, matte (500)", "Notebook A5 dotted",
            "Gift wrap roll 10 m", "Shipping labels A6 (roll)", "Paper bags, medium (100)",
            "Recycled copy paper A3 (ream)", "Presentation folders (50)"), "us", True),
    Vendor("Blue Harbor Logistics Ltd", "GB123456789", "VAT Reg No", "GBP",
           ("Unit 7, Example Quay", "Portsmouth Demo Estate"),
           "blueharbor-logistics.example", "BHL/26/{n:04d}",
           ("Pallet storage, per week", "Container handling fee", "Customs documentation",
            "Last-mile delivery, zone 2", "Fuel surcharge", "Shrink wrapping, per pallet",
            "Express courier, next day", "Warehouse picking, per order",
            "Insurance cover, per shipment", "Forklift hire, per hour", "Cross-docking service",
            "Returns processing, per parcel"), "gb", True),
    Vendor("Siam Cloud Hosting Co., Ltd.", "TH0105569876543", "Tax ID", "USD",
           ("99 Sample Tower, Floor 21", "Demo District, Bangkok"),
           "siamcloud-hosting.example", "SCH-{n:05d}",
           ("Virtual server 4 vCPU / 8 GB, monthly", "Block storage 500 GB, monthly",
            "Managed database, small", "Bandwidth overage per TB", "Daily backups, monthly",
            "Load balancer, monthly", "SSL certificate, annual", "Support plan, business",
            "Object storage 1 TB, monthly", "DDoS protection, monthly",
            "Snapshot storage 100 GB", "Consulting, per hour"), "us", True),
    Vendor("Quellbrunn Werkzeug GmbH", "DE312456789", "USt-IdNr.", "EUR",
           ("Beispielstrasse 14", "12345 Musterstadt"),
           "quellbrunn-werkzeug.example", "RE-2026-{n:04d}",
           ("Kugellager 6204-2RS", "Zahnriemen HTD 8M", "Hydraulikschlauch DN10, 1 m",
            "Sechskantschrauben M8x40 (100 St.)", "Wellendichtring 35x52x7",
            "Linearführung 20 mm, 1 m", "Druckluftkupplung NW 7,2",
            "Schmierfett, Kartusche 400 g", "Keilriemen SPA 1250", "Kupplungsstück 24 mm",
            "Sensor induktiv M12", "Montage, per hour"), "de", True),
    Vendor("Corvanne Bureautique SARL", "FR40123456789", "N° TVA", "EUR",
           ("17 rue de l'Exemple", "75000 Villedemo"),
           "corvanne-bureautique.example", "F{yy}{n:05d}",
           ("Ramette papier A4 80 g", "Classeur à levier dos 80 mm",
            "Stylos bille bleus (lot de 50)", "Agrafeuse de bureau", "Cartouche toner noir",
            "Bloc-notes A5 quadrillé", "Chemises cartonnées (lot de 100)",
            "Étiquettes adresse (boîte)", "Lampe de bureau LED", "Corbeille à courrier",
            "Tableau blanc 90 x 60 cm", "Housse de protection écran"), "fr", True),
    Vendor("Mekong Bluefin Packaging JSC", "0312345678", "MST", "VND",
           ("45 Example Street, Ward 9", "Demo District, Ho Chi Minh City"),
           "mekong-bluefin.example", "{n:08d}",
           ("Carton box 5-ply 40x30x30 cm", "Bubble wrap roll 1.2 m x 100 m",
            "Packing tape 48 mm (6 rolls)", "Kraft mailer bag A4",
            "Foam corner protectors (100)", "Stretch film 500 mm", "Printed product sleeve",
            "Paper void fill (bale)", "Pallet wrap service", "Custom logo sticker (1000)",
            "Corrugated divider set", "Tamper-evident seal (500)"), "vn", True),
    Vendor("Pennwick Stationers Ltd", "GB987654321", "VAT Reg No", "GBP",
           ("3 Sample Lane", "Oxbridge Demo Town"),
           "pennwick-stationers.example", "PS-{n:04d}",
           ("Fountain pen ink, black (6)", "Hardback notebook A4", "Correspondence cards (50)",
            "Desk diary 2027", "Envelopes DL white (500)", "Leather document wallet",
            "Pencils HB (box of 12)", "Wax seal kit", "Letter tray, walnut",
            "Paper clips, large (1000)", "Highlighters, assorted (4)", "Guest book, linen"),
           "gb", True),
)

UNKNOWN_VENDORS: tuple[Vendor, ...] = (
    Vendor("Orbital Kettle Supplies LLC", "US-98-7654321", "EIN", "USD",
           ("500 Imaginary Blvd", "Nowhere, ST 00000"),
           "orbital-kettle.example", "OK-{n:04d}",
           ("Kettle descaling service", "Breakroom kettle 1.7 L", "Water filter cartridges (3)",
            "Coffee beans 1 kg", "Tea selection box", "Mugs, white (12)"), "us", False),
    Vendor("Zephyr Quill Trading Ltd", None, "VAT Reg No", "GBP",
           ("Flat 2, 9 Fictional Row", "Demoshire"),
           "zephyr-quill.example", "ZQ{n:04d}",
           ("Calligraphy workshop seat", "Quill pen set", "Parchment paper (50)",
            "Ink pot, indigo", "Nib assortment", "Blotting paper (25)"), "gb", False),
)

BILL_TO = ("Lanternfish Studio Co., Ltd.", "Accounts Payable", "1 Placeholder Plaza, Bangkok")

TAX_RATES: dict[str, tuple[str, ...]] = {
    "USD": ("0", "5", "8.25"), "GBP": ("20", "5", "0"), "EUR": ("19", "7", "20", "0"),
    "VND": ("10", "8", "0"),
}

DATE_STYLES_BY_LOCALE: dict[str, tuple[str, ...]] = {
    "us": ("us_long", "short", "iso"), "gb": ("long", "dmy_slash", "iso"),
    "de": ("dotted", "iso", "long"), "fr": ("dotted", "long", "iso"),
    "vn": ("dmy_slash", "iso", "short"),
}

NUMBER_STYLE_BY_LOCALE = {"us": "us", "gb": "us", "de": "eu", "fr": "eu", "vn": "vn"}
