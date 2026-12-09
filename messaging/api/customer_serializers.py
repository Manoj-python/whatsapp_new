# messaging2/api/customer_serializers.py

from rest_framework import serializers
from messaging.models import Case, CaseComment
import os

# ─── Source from the caller's created_by ───────────────────────
# First prefix that matches wins (so "Email (regulator)" before "Email").
# Values are existing Case.source choices; unknown callers keep
# "Customer Portal", the value this API always set.
SOURCE_BY_CREATED_BY = [
    ("Email (regulator)", "Notice"),
    ("Email", "email"),
    ("WhatsApp bot", "Whatsapp"),
    ("Care desk call", "Call"),
    ("Visitors desk", "Physicalvisit"),
    ("Executive app", "Physicalvisit"),
]


def source_for(created_by):
    created_by = (created_by or "").strip()
    for prefix, source in SOURCE_BY_CREATED_BY:
        if created_by.startswith(prefix):
            return source
    return "Customer Portal"


# ─── File Size Limits ──────────────────────────────────────────

MAX_FILE_SIZE = {
    'image': 5 * 1024 * 1024,       # 5 MB
    'video': 16 * 1024 * 1024,      # 16 MB
    'audio': 16 * 1024 * 1024,      # 16 MB
    'document': 100 * 1024 * 1024,  # 100 MB
}

def validate_file_size(file_obj):
    ext = os.path.splitext(file_obj.name)[1].lower()
    if ext in ['.jpg', '.jpeg', '.png', '.gif', '.webp']:
        limit = MAX_FILE_SIZE['image']
    elif ext in ['.mp4', '.mov', '.avi', '.mkv', '.3gp']:
        limit = MAX_FILE_SIZE['video']
    elif ext in ['.mp3', '.wav', '.ogg', '.m4a', '.webm', '.mpga', '.aac']:
        limit = MAX_FILE_SIZE['audio']
    else:
        limit = MAX_FILE_SIZE['document']

    if file_obj.size > limit:
        raise serializers.ValidationError(
            f"File too large. Max {limit // (1024*1024)}MB for this file type."
        )
    return file_obj


# ─── Create Ticket ─────────────────────────────────────────────


class CustomerTicketCreateSerializer(serializers.ModelSerializer):
    attachment = serializers.FileField(write_only=True, required=False)

    class Meta:
        model = Case
        fields = [
            'customer_name', 'mobile', 'email',
            'loan_number', 'vehicle_number',
            'issue_description', 'attachment',
            'group', 'subgroup', 'category','employee_number'
        ]
        extra_kwargs = {
            'group': {'required': False, 'allow_null': True},
            'subgroup': {'required': False, 'allow_null': True},
            'category': {'required': True},
            'issue_description': {'required': True},
            'loan_number': {'required': False, 'allow_null': True, 'allow_blank': True},
            'vehicle_number': {'required': False, 'allow_null': True, 'allow_blank': True},
            'employee_number': {
                'required': False,
                'allow_null': True,
                'allow_blank': True,
            },   
        }

    def validate(self, data):
        if not data.get('mobile') and not data.get('email'):
            raise serializers.ValidationError("Mobile or Email is required.")
        
        if not data.get('category'):
            raise serializers.ValidationError("Category is required.")
            
        return data

    def create(self, validated_data):
        from django.utils import timezone
        import uuid

        attachment = validated_data.pop('attachment', None)
        category_obj = validated_data.get('category')
        
        # ─── Auto-assign Group from Category ──────────────
        if category_obj and category_obj.group:
            validated_data['group'] = category_obj.group

        # Auto‑generate case ID
        case_id = f"CASE-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        validated_data['case_id'] = case_id
        validated_data['status'] = 'Open'
        validated_data['current_level'] = 'ESC2'
        validated_data['priority'] = 'Medium'
        
        # Get created_by from context or use default
        created_by = self.context.get('request').data.get('created_by', 'Customer Portal')
        validated_data['created_by'] = created_by
        validated_data['source'] = source_for(created_by)
        
        app = self.context.get('app', 'sms')
        validated_data['source_app'] = app

        case = super().create(validated_data)

        # Handle attachment
        if attachment:
            validate_file_size(attachment)
            from django.core.files.storage import default_storage
            from django.core.files.base import ContentFile
            saved_path = default_storage.save(
                f"customer_attachments/{case.case_id}_{attachment.name}",
                ContentFile(attachment.read())
            )
            CaseComment.objects.create(
                case=case,
                agent_name="Customer",
                comment=f"📎 Attachment: {attachment.name}",
                is_internal=False,
            )
            case.issue_description += f"\n\n📎 Attachment: {attachment.name}"
            case.save(update_fields=['issue_description'])

        # ✅ Send open message only if NOT MeghaAI
        skip_open = self.context.get('skip_open_message', False)
        
        if not skip_open and created_by != "MeghaAI":
            from messaging2.tasks import send_ticket_open_message
            send_ticket_open_message.delay('sms', case.id)
            print(f"📤 Open message SENT for ticket: {case.case_id}")
        else:
            # Mark as sent so it won't be sent later
            case.ticket_open_message_sent = True
            case.save(update_fields=['ticket_open_message_sent'])
            print(f"🔄 Open message SKIPPED for MeghaAI ticket: {case.case_id}")

        return case

# ─── Customer Comment ──────────────────────────────────────────

class CustomerCommentSerializer(serializers.ModelSerializer):
    attachment = serializers.FileField(write_only=True, required=False)

    class Meta:
        model = CaseComment
        fields = ['comment', 'attachment']

    def create(self, validated_data):
        attachment = validated_data.pop('attachment', None)
        comment = validated_data.get('comment', '')

        if attachment:
            validate_file_size(attachment)
            from django.core.files.storage import default_storage
            from django.core.files.base import ContentFile
            saved_path = default_storage.save(
                f"customer_comments/{self.context['case'].case_id}_{attachment.name}",
                ContentFile(attachment.read())
            )
            comment = (comment + f"\n\n📎 Attachment: {attachment.name}") if comment else f"📎 Attachment: {attachment.name}"

        from messaging2.models import Agent  # comments need an agent row (agent_id NOT NULL)
        return CaseComment.objects.create(
            case=self.context['case'],
            agent=Agent.objects.filter(agent_id="BOT-WHATSAPP").first(),
            agent_name="Customer",
            comment=comment,
            is_internal=False,
        )


# ─── Ticket Detail (for customer view) ────────────────────────

class CustomerTicketDetailSerializer(serializers.ModelSerializer):
    comments = serializers.SerializerMethodField()
    status_display = serializers.SerializerMethodField()

    class Meta:
        model = Case
        fields = [
            'case_id', 'customer_name', 'mobile', 'email',
            'loan_number', 'vehicle_number',
            'issue_description', 'status', 'priority',
            'current_level', 'created_at', 'updated_at', 'resolved_at',
            'resolution_notes', 'reopen_count', 'comments',
            'status_display', 'customer_token'
        ]

    def get_comments(self, obj):
        qs = obj.comments.filter(is_internal=False).order_by('created_at')
        return [
            {
                'comment': c.comment,
                'agent_name': c.agent_name,
                'created_at': c.created_at.isoformat()
            }
            for c in qs
        ]

    def get_status_display(self, obj):
        mapping = {
            'Open': '🟢 Open',
            'In Progress': '🟡 In Progress',
            'Resolved': '✅ Resolved',
            'Closed': '🔒 Closed',
            'Reopened': '🔄 Reopened'
        }
        return mapping.get(obj.status, obj.status)


# ─── Ticket List (for customer dashboard) ─────────────────────

# messaging2/api/customer_serializers.py

class CustomerTicketListSerializer(serializers.ModelSerializer):
    """List serializer with detailed fields for case overview."""
    status_display = serializers.SerializerMethodField()
    level_display = serializers.SerializerMethodField()
    last_escalation_reason = serializers.SerializerMethodField()
    
    # ForeignKey fields nunchi names extract cheyyataniki
    group_name = serializers.CharField(source='group.name', read_only=True, default=None)
    subgroup_name = serializers.CharField(source='subgroup.name', read_only=True, default=None)

    class Meta:
        model = Case
        fields = [
            'case_id', 'customer_name', 'mobile', 'email',
            'loan_number', 'vehicle_number',
            'issue_description',      # ✅ issue description
            'status', 'priority',
            'current_level',           # ✅ current level (ESC1, ESC2..)
            'created_at', 'updated_at',
            'resolved_at', 
            'resolution_notes',        # ✅ resolution notes (if resolved)
            'reopen_count', 
            'status_display', 
            'level_display',
            'customer_token',
            'group_name',   
            'last_escalation_reason',             # ✅ department name
            'subgroup_name',
            'employee_number'            # ✅ subgroup name
        ]
    def get_last_escalation_reason(self, obj):
        last_log = obj.escalation_logs.order_by('-created_at').first()
        return last_log.reason if last_log else None

    def get_status_display(self, obj):
        mapping = {
            'Open': '🟢 Open',
            'In Progress': '🟡 In Progress',
            'Resolved': '✅ Resolved',
            'Closed': '🔒 Closed',
            'Reopened': '🔄 Reopened'
        }
        return mapping.get(obj.status, obj.status)

    def get_level_display(self, obj):
        level = obj.current_level or 'ESC1'
        icons = {
            'ESC1': '📞', 'ESC2': '⚖️', 'ESC3': '⭐',
            'ESC4': '📊', 'ESC5': '🔒', 'RESOLVED': '✅', 'CLOSED': '🔒'
        }
        return f"{icons.get(level, '')} {level}"



from financehub.models import EmployeeMaster
class EmployeeMasterSerializer(serializers.ModelSerializer):
    class Meta:
        model=EmployeeMaster
        fields=['employee_number','employee_name']
