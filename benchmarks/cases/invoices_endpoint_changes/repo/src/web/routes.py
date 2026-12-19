"""Pages of OUR customer portal (we serve these URLs, we don't call them)."""
from src.web.app import app


@app.route("/invoices")
def invoices_page():
    return "invoices.html"


@app.route("/invoices/<invoice_id>")
def invoice_page(invoice_id: str):
    return "invoice.html"
