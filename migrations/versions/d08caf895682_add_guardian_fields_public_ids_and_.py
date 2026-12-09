"""Add guardian fields, public IDs and parent link OTP support."""

from alembic import op
import sqlalchemy as sa

revision = "d08caf895682"
down_revision = "7cf3cc1f381c"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()

    with op.batch_alter_table("parents") as batch_op:
        batch_op.add_column(
            sa.Column("public_parent_id", sa.String(32), nullable=True)
        )
        batch_op.create_index(
            "ix_parents_public_parent_id",
            ["public_parent_id"],
            unique=True
        )

    with op.batch_alter_table("students") as batch_op:
        batch_op.add_column(
            sa.Column("public_student_id", sa.String(32), nullable=True)
        )
        batch_op.add_column(
            sa.Column("guardian_email", sa.String(150), nullable=True)
        )
        batch_op.add_column(
            sa.Column("guardian_phone", sa.String(20), nullable=True)
        )
        batch_op.create_index(
            "ix_students_guardian_email",
            ["guardian_email"],
            unique=False
        )
        batch_op.create_index(
            "ix_students_public_student_id",
            ["public_student_id"],
            unique=True
        )

    # Existing records receive permanent public IDs in primary-key order.
    students = bind.execute(
        sa.text("SELECT id FROM students ORDER BY id")
    ).fetchall()

    for number, row in enumerate(students, start=1):
        bind.execute(
            sa.text(
                "UPDATE students SET public_student_id = :public_id "
                "WHERE id = :record_id"
            ),
            {
                "public_id": f"YOU-AI-STU-{number}",
                "record_id": row[0]
            }
        )

    parents = bind.execute(
        sa.text("SELECT id FROM parents ORDER BY id")
    ).fetchall()

    for number, row in enumerate(parents, start=1):
        bind.execute(
            sa.text(
                "UPDATE parents SET public_parent_id = :public_id "
                "WHERE id = :record_id"
            ),
            {
                "public_id": f"YOU-AI-PAR-{number}",
                "record_id": row[0]
            }
        )

    # Preserve existing tables; create only missing Parent OTP tables.
    inspector = sa.inspect(bind)

    if not inspector.has_table("public_id_counters"):
        op.create_table(
            "public_id_counters",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("entity_type", sa.String(20), nullable=False, unique=True),
            sa.Column("last_value", sa.Integer(), nullable=False),
        )

    inspector = sa.inspect(bind)

    if not inspector.has_table("parent_link_otps"):
        op.create_table(
            "parent_link_otps",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("parent_id", sa.Integer(), sa.ForeignKey("parents.id"), nullable=False),
            sa.Column("student_id", sa.Integer(), sa.ForeignKey("students.id"), nullable=False),
            sa.Column("otp_hash", sa.String(128), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("consumed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )

    # Create only missing indexes.
    for table, index_name, columns in (
        ("parent_link_otps", "ix_parent_link_otps_parent_id", ["parent_id"]),
        ("parent_link_otps", "ix_parent_link_otps_student_id", ["student_id"]),
        ("parent_link_otps", "ix_parent_link_otps_expires_at", ["expires_at"]),
    ):
        existing_indexes = {
            item["name"] for item in sa.inspect(bind).get_indexes(table)
        }
        if index_name not in existing_indexes:
            op.create_index(index_name, table, columns)

    # Initialize counters without overwriting existing counter records.
    for entity_type, record_count in (
        ("student", len(students)),
        ("parent", len(parents)),
    ):
        existing = bind.execute(
            sa.text(
                "SELECT last_value FROM public_id_counters "
                "WHERE entity_type = :entity_type"
            ),
            {"entity_type": entity_type},
        ).scalar()

        if existing is None:
            bind.execute(
                sa.text(
                    "INSERT INTO public_id_counters "
                    "(entity_type, last_value) "
                    "VALUES (:entity_type, :last_value)"
                ),
                {
                    "entity_type": entity_type,
                    "last_value": record_count,
                },
            )
        elif existing < record_count:
            bind.execute(
                sa.text(
                    "UPDATE public_id_counters "
                    "SET last_value = :last_value "
                    "WHERE entity_type = :entity_type"
                ),
                {
                    "entity_type": entity_type,
                    "last_value": record_count,
                },
            )


def downgrade():
    # Preserve counter/OTP tables and their data.
    # Only remove columns introduced by this revision.
    with op.batch_alter_table("students") as batch_op:
        batch_op.drop_index("ix_students_public_student_id")
        batch_op.drop_index("ix_students_guardian_email")
        batch_op.drop_column("guardian_phone")
        batch_op.drop_column("guardian_email")
        batch_op.drop_column("public_student_id")

    with op.batch_alter_table("parents") as batch_op:
        batch_op.drop_index("ix_parents_public_parent_id")
        batch_op.drop_column("public_parent_id")
