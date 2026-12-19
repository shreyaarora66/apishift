"""Health check endpoint of OUR web service (polled by the load balancer)."""


def health() -> dict:
    return {"status": "ok", "version": "4.2.0"}
