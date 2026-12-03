from django.apps import AppConfig


class CommerceConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "commerce"

    def ready(self):
        from django.db.models.signals import pre_migrate

        from commerce.migrations._weight_rollback import guard_weight_rollback_plan

        pre_migrate.connect(guard_weight_rollback_plan, sender=self)
