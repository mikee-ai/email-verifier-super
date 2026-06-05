SPARK := spark
REMOTE := ~/email-verifier-super

.PHONY: sync up down logs ps restart smoke

sync:
	rsync -avz --delete --exclude '.env' --exclude 'data' ./ $(SPARK):$(REMOTE)/

up: sync
	ssh $(SPARK) "cd $(REMOTE) && [ -f .env ] || cp .env.example .env && docker compose up -d --build"

down:
	ssh $(SPARK) "cd $(REMOTE) && docker compose down"

logs:
	ssh $(SPARK) "cd $(REMOTE) && docker compose logs -f --tail=200"

ps:
	ssh $(SPARK) "cd $(REMOTE) && docker compose ps"

restart:
	ssh $(SPARK) "cd $(REMOTE) && docker compose restart aggregator"

smoke:
	@echo "== valid ==" && curl -s 'http://$(SPARK):8400/verify?email=mikee@mikee.ai' | jq .verdict,.confidence,.engines_used
	@echo "== syntax-bad ==" && curl -s 'http://$(SPARK):8400/verify?email=not-an-email' | jq .verdict,.confidence
	@echo "== disposable ==" && curl -s 'http://$(SPARK):8400/verify?email=test@mailinator.com' | jq .verdict,.is_disposable
	@echo "== role ==" && curl -s 'http://$(SPARK):8400/verify?email=info@stripe.com' | jq .verdict,.is_role_account
	@echo "== typo ==" && curl -s 'http://$(SPARK):8400/verify?email=mikee@gmial.com' | jq .typo_suggestion
	@echo "== stats ==" && curl -s 'http://$(SPARK):8400/stats' | jq
