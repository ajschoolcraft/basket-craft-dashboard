import datetime
import os

import pandas as pd
import snowflake.connector
import streamlit as st
from dotenv import load_dotenv

load_dotenv()

TIMESTAMP_FIX = (
    "TO_TIMESTAMP(DATE_PART(EPOCH_SECOND, CREATED_AT)::NUMBER / 1000000000, 0)"
)


def get_connection():
    return snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        password=os.environ["SNOWFLAKE_PASSWORD"],
        role=os.environ["SNOWFLAKE_ROLE"],
        warehouse=os.environ["SNOWFLAKE_WAREHOUSE"],
        database=os.environ["SNOWFLAKE_DATABASE"],
        schema=os.environ["SNOWFLAKE_SCHEMA"],
    )


@st.cache_data(ttl=300)
def get_dimension_table_row_count():
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = %s AND table_type = 'BASE TABLE' "
            "ORDER BY CASE WHEN LOWER(table_name) LIKE 'dim%%' THEN 0 ELSE 1 END, "
            "table_name LIMIT 1",
            (os.environ["SNOWFLAKE_SCHEMA"].upper(),),
        )
        row = cur.fetchone()
        if not row:
            return None, None

        table_name = row[0]
        cur.execute(f'SELECT COUNT(*) FROM "{table_name}"')
        count = cur.fetchone()[0]
        return table_name, count
    finally:
        conn.close()


@st.cache_data(ttl=300)
def get_headline_metrics():
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(f"""
            WITH monthly AS (
                SELECT
                    DATE_TRUNC('MONTH', {TIMESTAMP_FIX}) AS month,
                    COUNT(*)            AS total_orders,
                    SUM(PRICE_USD)      AS revenue,
                    SUM(ITEMS_PURCHASED) AS items_sold
                FROM RAW_ORDERS
                GROUP BY 1
                ORDER BY 1 DESC
            )
            SELECT
                month,
                total_orders,
                revenue,
                items_sold,
                CASE WHEN total_orders > 0
                     THEN revenue / total_orders
                     ELSE 0 END AS aov
            FROM monthly
            LIMIT 2
        """)
        rows = cur.fetchall()
        if len(rows) < 2:
            return None

        current = rows[0]
        prior = rows[1]
        return {
            "revenue": (float(current[2]), float(prior[2])),
            "orders": (int(current[1]), int(prior[1])),
            "aov": (float(current[4]), float(prior[4])),
            "items": (int(current[3]), int(prior[3])),
        }
    finally:
        conn.close()


@st.cache_data(ttl=300)
def get_daily_revenue():
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(f"""
            SELECT
                {TIMESTAMP_FIX}::DATE AS day,
                SUM(PRICE_USD) AS revenue
            FROM RAW_ORDERS
            GROUP BY 1
            ORDER BY 1
        """)
        rows = cur.fetchall()
        df = pd.DataFrame(rows, columns=["Date", "Revenue"])
        df["Revenue"] = df["Revenue"].astype(float)
        return df
    finally:
        conn.close()


@st.cache_data(ttl=300)
def get_product_revenue():
    conn = get_connection()
    try:
        cur = conn.cursor()
        oi_ts = TIMESTAMP_FIX.replace("CREATED_AT", "oi.CREATED_AT")
        cur.execute(f"""
            SELECT
                {oi_ts}::DATE AS day,
                p.PRODUCT_NAME,
                SUM(oi.PRICE_USD) AS revenue
            FROM RAW_ORDER_ITEMS oi
            JOIN RAW_PRODUCTS p ON oi.PRODUCT_ID = p.PRODUCT_ID
            GROUP BY 1, 2
            ORDER BY 1
        """)
        rows = cur.fetchall()
        df = pd.DataFrame(rows, columns=["Date", "Product", "Revenue"])
        df["Revenue"] = df["Revenue"].astype(float)
        return df
    finally:
        conn.close()


@st.cache_data(ttl=300)
def get_product_cooccurrence():
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT
                p1.PRODUCT_NAME AS product,
                p2.PRODUCT_NAME AS paired_with,
                COUNT(DISTINCT oi1.ORDER_ID) AS shared_orders
            FROM RAW_ORDER_ITEMS oi1
            JOIN RAW_ORDER_ITEMS oi2
                ON oi1.ORDER_ID = oi2.ORDER_ID
                AND oi1.PRODUCT_ID != oi2.PRODUCT_ID
            JOIN RAW_PRODUCTS p1 ON oi1.PRODUCT_ID = p1.PRODUCT_ID
            JOIN RAW_PRODUCTS p2 ON oi2.PRODUCT_ID = p2.PRODUCT_ID
            GROUP BY 1, 2
            ORDER BY 1, 3 DESC
        """)
        rows = cur.fetchall()
        return pd.DataFrame(rows, columns=["Product", "Paired With", "Shared Orders"])
    finally:
        conn.close()


def fmt_dollar(val):
    return f"${val:,.2f}"


def fmt_int(val):
    return f"{val:,}"


def delta_str(current, prior, prefix=""):
    if prior == 0:
        return None
    pct = (current - prior) / prior * 100
    sign = "+" if pct >= 0 else ""
    return f"{sign}{pct:.1f}%"


st.title("Basket Craft Dashboard")

# --- Headline metrics ---
st.header("Headline Metrics")

try:
    metrics = get_headline_metrics()
    if metrics:
        c1, c2, c3, c4 = st.columns(4)
        rev_cur, rev_prior = metrics["revenue"]
        c1.metric("Total Revenue", fmt_dollar(rev_cur), delta_str(rev_cur, rev_prior))

        ord_cur, ord_prior = metrics["orders"]
        c2.metric("Total Orders", fmt_int(ord_cur), delta_str(ord_cur, ord_prior))

        aov_cur, aov_prior = metrics["aov"]
        c3.metric("Avg Order Value", fmt_dollar(aov_cur), delta_str(aov_cur, aov_prior))

        items_cur, items_prior = metrics["items"]
        c4.metric("Items Sold", fmt_int(items_cur), delta_str(items_cur, items_prior))

        st.caption("Most recent month vs. prior month. Cached for 5 minutes.")
    else:
        st.warning("Not enough monthly data to compute metrics.")
except Exception as e:
    st.error(f"Failed to load headline metrics: {e}")

# --- Date filter (sidebar) ---
revenue_df = get_daily_revenue()
min_date = revenue_df["Date"].min()
max_date = revenue_df["Date"].max()

st.sidebar.header("Filters")
start_date = st.sidebar.date_input(
    "Start date", value=min_date, min_value=min_date, max_value=max_date
)
end_date = st.sidebar.date_input(
    "End date", value=max_date, min_value=min_date, max_value=max_date
)

# --- Revenue trend ---
st.header("Revenue Trend")

try:
    filtered = revenue_df[
        (revenue_df["Date"] >= start_date) & (revenue_df["Date"] <= end_date)
    ]
    if not filtered.empty:
        st.line_chart(filtered, x="Date", y="Revenue")
    else:
        st.info("No data in the selected date range.")
except Exception as e:
    st.error(f"Failed to load revenue trend: {e}")

# --- Top products by revenue ---
st.header("Top Products by Revenue")

try:
    product_df = get_product_revenue()
    if not product_df.empty:
        filtered_products = product_df[
            (product_df["Date"] >= start_date) & (product_df["Date"] <= end_date)
        ]
        top_products = (
            filtered_products.groupby("Product", as_index=False)["Revenue"]
            .sum()
            .sort_values("Revenue", ascending=False)
        )
        if not top_products.empty:
            top_products["Product"] = pd.Categorical(
                top_products["Product"],
                categories=top_products["Product"].tolist(),
                ordered=True,
            )
            st.bar_chart(top_products, x="Product", y="Revenue")
        else:
            st.info("No product data in the selected date range.")
    else:
        st.warning("No product revenue data available.")
except Exception as e:
    st.error(f"Failed to load product revenue: {e}")

# --- Bundle finder ---
st.header("Bundle Finder")

try:
    cooccurrence_df = get_product_cooccurrence()
    if not cooccurrence_df.empty:
        products = sorted(cooccurrence_df["Product"].unique())
        selected = st.selectbox("Select a product", products)

        pairs = (
            cooccurrence_df[cooccurrence_df["Product"] == selected]
            .sort_values("Shared Orders", ascending=False)
            .reset_index(drop=True)
        )
        pairs.index = pairs.index + 1
        st.dataframe(
            pairs[["Paired With", "Shared Orders"]],
            use_container_width=True,
        )
    else:
        st.warning("No co-occurrence data available.")
except Exception as e:
    st.error(f"Failed to load bundle data: {e}")

# --- Smoke test ---
st.header("Snowflake Smoke Test")

try:
    table_name, row_count = get_dimension_table_row_count()
    if table_name:
        st.metric(label=f"Row count — {table_name}", value=f"{row_count:,}")
        st.caption("Cached for 5 minutes.")
    else:
        st.warning("No tables found in the configured schema.")
except Exception as e:
    st.error(f"Snowflake connection failed: {e}")
