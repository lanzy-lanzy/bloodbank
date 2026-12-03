release: python manage.py collectstatic --noinput && python manage.py migrate --noinput && python manage.py seed_deploy && python manage.py seed_deploy_users
web: python manage.py collectstatic --noinput && python manage.py migrate --noinput && python manage.py seed_deploy && python manage.py seed_deploy_users && gunicorn config.wsgi:application --bind 0.0.0.0:${PORT:-8000} --workers 3
