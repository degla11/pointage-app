from django.shortcuts import render, redirect
import requests

FASTAPI_UPLOAD_URL = "http://127.0.0.1:8001/api/attendance/upload-zip"
FASTAPI_LEAVES_URL = "http://127.0.0.1:8001/api/admin/leaves"
FASTAPI_LEAVES_DELETE_URL = "http://127.0.0.1:8001/api/admin/leaves/{leave_id}/delete"


def home(request):
    if request.method == "POST" and request.FILES.get("zip_file"):
        zip_file = request.FILES["zip_file"]
        files = {"file": (zip_file.name, zip_file.read(), "application/zip")}

        try:
            r = requests.post(FASTAPI_UPLOAD_URL, files=files, timeout=180)
            r.raise_for_status()
            data = r.json()
            return render(request, "home.html", {"data": data})
        except Exception as e:
            return render(request, "home.html", {"error": str(e)})

    return render(request, "home.html")


def admin_leaves(request):
    error = None
    success = None

    # Add leave/authorization
    if request.method == "POST":
        action = request.POST.get("action")

        if action == "create":
            try:
                payload = {
                    "employee_id": request.POST.get("employee_id", "").strip(),
                    "type": request.POST.get("type", "").strip(),   # CONGE_PAYE / AUTORISATION / ...
                    "mode": request.POST.get("mode", "").strip(),   # DAY / HALF_DAY / HOUR
                    "start": request.POST.get("start", "").strip(),
                    "end": request.POST.get("end", "").strip() or None,
                    "hours": float(request.POST.get("hours")) if request.POST.get("hours") else None,
                    "comment": request.POST.get("comment", "").strip(),
                }

                r = requests.post(FASTAPI_LEAVES_URL, json=payload, timeout=30)
                r.raise_for_status()
                success = "Congé / Autorisation ajouté(e) ✅"
            except Exception as e:
                error = str(e)

        elif action == "delete":
            try:
                leave_id = request.POST.get("leave_id", "").strip()
                if leave_id:
                    url = FASTAPI_LEAVES_DELETE_URL.format(leave_id=leave_id)
                    r = requests.post(url, timeout=30)
                    r.raise_for_status()
                    success = "Supprimé ✅"
            except Exception as e:
                error = str(e)

    # List leaves
    leaves = []
    try:
        r = requests.get(FASTAPI_LEAVES_URL, timeout=30)
        r.raise_for_status()
        leaves = r.json().get("leaves", [])
    except Exception as e:
        error = error or str(e)

    leaves.sort(key=lambda x: x.get("created_at", ""), reverse=True)

    return render(request, "admin_leaves.html", {"leaves": leaves, "error": error, "success": success})
