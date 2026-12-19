"""Minimal router for OUR customer portal."""


class Router:
    def __init__(self):
        self.routes = {}

    def route(self, path: str):
        def register(func):
            self.routes[path] = func
            return func
        return register


app = Router()
