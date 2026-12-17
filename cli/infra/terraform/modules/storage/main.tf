locals {
  provisioned = var.billing_mode == "PROVISIONED"
}

# jobs: PK=JOB#<id>|IDEM#<key>, SK=META|EVT#<ts>#<seq>
resource "aws_dynamodb_table" "jobs" {
  name           = "${var.name_prefix}-jobs"
  billing_mode   = var.billing_mode
  read_capacity  = local.provisioned ? var.read_capacity : null
  write_capacity = local.provisioned ? var.write_capacity : null
  hash_key       = "PK"
  range_key      = "SK"

  attribute {
    name = "PK"
    type = "S"
  }

  attribute {
    name = "SK"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = var.enable_ttl
  }

  tags = var.tags
}

# selectors: PK=SEL#<domain>#<page_type>, SK=FIELD#<name>#V<n>
resource "aws_dynamodb_table" "selectors" {
  name           = "${var.name_prefix}-selectors"
  billing_mode   = var.billing_mode
  read_capacity  = local.provisioned ? var.read_capacity : null
  write_capacity = local.provisioned ? var.write_capacity : null
  hash_key       = "PK"
  range_key      = "SK"

  attribute {
    name = "PK"
    type = "S"
  }

  attribute {
    name = "SK"
    type = "S"
  }

  tags = var.tags
}
