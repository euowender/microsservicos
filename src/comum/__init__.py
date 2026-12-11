"""Infraestrutura compartilhada entre os serviços.

Contém apenas preocupações transversais (observabilidade, resiliência,
mensageria, contratos). Nenhuma regra de negócio vive aqui: cada serviço
é dono do seu domínio e do seu banco.
"""
