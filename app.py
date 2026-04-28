import sqlite3
from pathlib import Path
from typing import List, Dict, Any

from flask import Flask, jsonify, render_template, request

DB_PATH = Path("products.db")
app = Flask(__name__)


def query_products(min_price: float) -> List[Dict[str, Any]]:
    if not DB_PATH.exists():
        return []

    with sqlite3.connect(DB_PATH) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT title, price, picture_href, product_href
            FROM products
            WHERE price > ?
            ORDER BY price ASC, title ASC
            """,
            (min_price,),
        ).fetchall()

    return [dict(row) for row in rows]


@app.route("/", methods=["GET"])
def index():
    raw_min_price = request.args.get("min_price", "")
    products = []
    error = ""
    min_price = None

    if raw_min_price:
        try:
            min_price = float(raw_min_price.replace(",", "."))
            products = query_products(min_price)
        except ValueError:
            error = "Sisesta hind numbrina, näiteks 100 või 100.50."

    return render_template(
        "index.html",
        products=products,
        min_price=min_price,
        raw_min_price=raw_min_price,
        error=error,
        database_exists=DB_PATH.exists(),
    )


@app.route("/api/products", methods=["GET"])
def api_products():
    raw_min_price = request.args.get("min_price", "0")
    try:
        min_price = float(raw_min_price.replace(",", "."))
    except ValueError:
        return jsonify({"error": "min_price peab olema number"}), 400

    return jsonify(query_products(min_price))


if __name__ == "__main__":
    app.run(debug=True)
