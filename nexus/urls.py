from django.urls import path

from . import browser_views as views

urlpatterns = [
    path("products/", views.browser_products, name="nexus-products"),
    path("product/", views.browser_product, name="nexus-product"),
    path("product-page/", views.browser_product_page, name="nexus-product-page"),
    path("run/", views.browser_run, name="nexus-run"),
    path("open/", views.browser_open, name="nexus-open"),
    path("login/", views.browser_login, name="nexus-login"),
]
