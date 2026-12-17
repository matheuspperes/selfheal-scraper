terraform {
  required_version = ">= 1.6"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.20"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # Estado local de propósito (custo zero). Contém a API key gerada: NÃO commite o .tfstate.
  backend "local" {
    path = "terraform.tfstate"
  }
}
