from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("admin-leaves/", views.admin_leaves, name="admin_leaves"),
]
